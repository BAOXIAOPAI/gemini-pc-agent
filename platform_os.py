"""Cross-platform OS abstraction layer for Gemini PC Agent (Windows + Linux + macOS).

Centralizes OS-specific operations (metrics, processes, windows, shells,
file permissions, and autostart) using Python stdlib + lightweight OS tools.
macOS desktop operations require a login session and the appropriate TCC permissions.
"""

from __future__ import annotations

import csv
import ctypes
import io
import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")
IS_MACOS = sys.platform == "darwin"


def os_family() -> str:
    """Return canonical lowercase platform family ('windows', 'linux', 'macos', or 'other')."""
    if IS_WINDOWS:
        return "windows"
    if IS_LINUX:
        return "linux"
    if IS_MACOS:
        return "macos"
    return "other"


def os_label() -> str:
    """Return human-readable OS label for diagnostics and UI."""
    if IS_WINDOWS:
        return "Windows"
    if IS_LINUX:
        return "Linux"
    if IS_MACOS:
        return "macOS"
    return sys.platform or "Unknown"


def default_server_name() -> str:
    """Return default MCP/Dashboard node identity for the active platform."""
    if IS_WINDOWS:
        return "WindowsPCAgent"
    if IS_LINUX:
        return "LinuxPCAgent"
    if IS_MACOS:
        return "MacOSPCAgent"
    return "PCAgent"

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

_CPU_LOCK = threading.Lock()
_LAST_WIN_CPU_TIMES: tuple[int, int, int] | None = None
_LAST_LINUX_CPU_TIMES: tuple[int, int] | None = None
_LAST_MACOS_CPU_TIMES: tuple[int, ...] | None = None


# ---------------------------------------------------------------------------
# Environment, Python venv, display, and shell helpers
# ---------------------------------------------------------------------------

# Safe environment variables that subprocesses may inherit (no secrets)
_SAFE_ENV_VARS = {
    "PATH",
    "PATHEXT",
    "COMSPEC",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "OS",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "PSMODULEPATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "PYTHONPATH",
    "NODE_PATH",
    "PYTHONIOENCODING",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMDATA",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
}


def filter_subprocess_env(explicit_env: dict[str, str] | None = None) -> dict[str, str]:
    """
    Return a safe environment for subprocess execution.

    Only allows a predefined safe list of environment variables from os.environ,
    plus any explicit environment variables passed in (which come from config, not secrets).
    This prevents leaking secrets like GEMINI_AGENT_TOKEN to child processes.
    """
    filtered = {}
    for k, v in os.environ.items():
        if k in _SAFE_ENV_VARS:
            filtered[k] = v
    # Add explicit env from config (not inherited secrets)
    if explicit_env:
        for k, v in explicit_env.items():
            filtered[str(k)] = str(v)
    return filtered


def venv_python(base_dir: Path, *, windowed: bool = False) -> Path:
    """Return the project's isolated .venv Python executable if present."""
    base = Path(base_dir)
    if IS_WINDOWS:
        if windowed:
            pw = base / ".venv" / "Scripts" / "pythonw.exe"
            if pw.exists():
                return pw
        py = base / ".venv" / "Scripts" / "python.exe"
        if py.exists():
            return py
    else:
        for name in ("python3", "python"):
            py = base / ".venv" / "bin" / name
            if py.exists():
                return py
    return Path(sys.executable)


def subprocess_popen_kwargs(*, detached: bool = False, no_window: bool = True) -> dict[str, Any]:
    """Return safe subprocess.Popen kwargs for the current platform."""
    if IS_WINDOWS:
        flags = 0
        if no_window:
            flags |= CREATE_NO_WINDOW
        if detached:
            flags |= CREATE_NEW_PROCESS_GROUP
        return {"creationflags": flags} if flags else {}
    return {"start_new_session": True} if detached else {}


def detect_display_env() -> dict[str, str]:
    """Detect desktop backend (not a guarantee of TCC permission or a logged-in user)."""
    if IS_WINDOWS:
        return {"session_type": "windows", "display": "", "wayland_display": ""}
    if IS_MACOS:
        return {"session_type": "macos", "display": "", "wayland_display": ""}

    wayland = os.environ.get("WAYLAND_DISPLAY", "").strip()
    display = os.environ.get("DISPLAY", "").strip()
    xdg = os.environ.get("XDG_SESSION_TYPE", "").strip().lower()

    if not wayland and not display and IS_LINUX:
        uid = os.getuid() if hasattr(os, "getuid") else 1000
        wayland_sock = Path(f"/run/user/{uid}/wayland-0")
        x0_sock = Path("/tmp/.X11-unix/X0")
        if wayland_sock.exists():
            wayland = "wayland-0"
        elif x0_sock.exists():
            display = ":0"

    if wayland or xdg == "wayland":
        session_type = "wayland"
    elif display or xdg == "x11":
        session_type = "x11"
    else:
        session_type = "headless"

    return {
        "session_type": session_type,
        "display": display,
        "wayland_display": wayland,
    }


def gui_env() -> dict[str, str]:
    """Return a safe environment for GUI applications with detected X11/Wayland vars."""
    # Start with filtered safe environment
    env = filter_subprocess_env()
    if IS_WINDOWS or IS_MACOS:
        return env
    info = detect_display_env()
    if info["display"] and not env.get("DISPLAY"):
        env["DISPLAY"] = info["display"]
    if info["wayland_display"] and not env.get("WAYLAND_DISPLAY"):
        env["WAYLAND_DISPLAY"] = info["wayland_display"]
    if not env.get("XAUTHORITY"):
        xauth = Path.home() / ".Xauthority"
        if xauth.exists():
            env["XAUTHORITY"] = str(xauth)
    return env


def ensure_display_env() -> dict[str, str]:
    """Populate DISPLAY / WAYLAND_DISPLAY / XAUTHORITY into os.environ on Linux if missing."""
    info = detect_display_env()
    if IS_WINDOWS or IS_MACOS:
        return info
    if info["display"] and not os.environ.get("DISPLAY"):
        os.environ["DISPLAY"] = info["display"]
    if info["wayland_display"] and not os.environ.get("WAYLAND_DISPLAY"):
        os.environ["WAYLAND_DISPLAY"] = info["wayland_display"]
    if not os.environ.get("XAUTHORITY"):
        xauth = Path.home() / ".Xauthority"
        if xauth.exists():
            os.environ["XAUTHORITY"] = str(xauth)
    return info


def find_binary(name: str, windows_fallbacks: tuple[str, ...] = ()) -> str | None:
    """Locate an executable in PATH or platform-specific standard locations."""
    hit = shutil.which(name)
    if hit:
        return hit
    if IS_WINDOWS:
        for fb in windows_fallbacks:
            if fb and Path(fb).exists():
                return fb
    if IS_MACOS and Path(name).name == name:
        candidates = [f"{folder}/{name}" for folder in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")]
        if name.lower() == "tailscale":
            candidates.insert(0, "/Applications/Tailscale.app/Contents/MacOS/Tailscale")
        for candidate in candidates:
            if Path(candidate).is_file() and os.access(candidate, os.X_OK):
                return candidate
    return None


def default_shell() -> str:
    """Return default shell name for the current OS."""
    if IS_WINDOWS:
        return "powershell"
    if IS_MACOS:
        return "zsh"
    return "bash" if shutil.which("bash") else "sh"


def build_shell_argv(command: str, shell: str | None = None) -> tuple[list[str], str]:
    """Return (argv, normalized_shell_name) to execute `command` safely."""
    req = (shell or "").strip().lower()
    if IS_WINDOWS:
        if req == "cmd":
            return ["cmd.exe", "/c", command], "cmd"
        return ["powershell.exe", "-NoProfile", "-NonInteractive", "-InputFormat", "None", "-Command", command], "powershell"

    if IS_MACOS:
        chosen = req if req in ("zsh", "bash", "sh") else default_shell()
        executable = find_binary(chosen) or f"/bin/{chosen}"
        return [executable, "-c" if chosen == "sh" else "-lc", command], chosen

    if req == "sh":
        return ["/bin/sh", "-c", command], "sh"
    bash_bin = shutil.which("bash") or "/bin/bash"
    if req in ("", "bash", "powershell", "cmd") and Path(bash_bin).exists():
        return [bash_bin, "-lc", command], "bash"
    return ["/bin/sh", "-c", command], "sh"


_PS_INLINE_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9_`])`([^`\r\n\s](?:[^`\r\n]{0,118}[^`\r\n\s])?|[^`\r\n\s])`(?![A-Za-z0-9_`$])"
)
_PS_OPEN_INLINE_CODE_TAIL_RE = re.compile(
    r"(?<![A-Za-z0-9_`])`(?:[^`\r\n\s][^`\r\n]{0,118}[^`\r\n\s]|[^`\r\n\s])$"
)
_PS_POST_CLOSE_QUOTE_CHARS = set(" \t\r\n;|&),]}")


def _buf_has_open_inline_code_tail(buf: list[str]) -> bool:
    """Return True if the current line in `buf` ends with an open inline-code backtick span."""
    if not buf:
        return False
    tail = "".join(buf)
    nl = tail.rfind("\n")
    line = tail[nl + 1 :] if nl >= 0 else tail
    return bool(_PS_OPEN_INLINE_CODE_TAIL_RE.search(line))


def _scan_ps_double_quoted(text: str, start: int, segments: list[tuple[str, str]]) -> int:
    """Scan a PowerShell double-quoted string starting after its opening `\"`."""
    n = len(text)
    i = start
    buf: list[str] = []
    while i < n:
        ch = text[i]
        if ch == "`":
            run_end = i
            while run_end < n and text[run_end] == "`":
                run_end += 1
            run_len = run_end - i
            if run_len >= 3:
                buf.append("`" * run_len)
                i = run_end
                continue
            if run_len == 2:
                # Legitimate PowerShell escaped literal backtick (``)
                buf.append("\x01\x01")
                i = run_end
                continue
            # Single backtick followed by double quote:
            # If an inline-code backtick span is already open on this line and `"` ends
            # the argument/token (not followed by another `"` or inner text), treat `` `" ``
            # as a closing Markdown backtick + closing string quote rather than an escaped quote.
            if i + 1 < n and text[i + 1] == '"':
                after_quote = text[i + 2] if i + 2 < n else ""
                if (not after_quote or after_quote in _PS_POST_CLOSE_QUOTE_CHARS) and _buf_has_open_inline_code_tail(buf):
                    buf.append("`")
                    i += 2
                    break
                buf.append("\x01\x01")
                i += 2
                continue
            buf.append("`")
            i += 1
            continue
        if ch == '"':
            if i + 1 < n and text[i + 1] == '"':
                # PowerShell doubled double-quote escape ("")
                buf.append("\x01\x01")
                i += 2
                continue
            i += 1
            break
        if ch == "$" and i + 1 < n and text[i + 1] == "(":
            # Recurse into $(...) subexpression so nested quotes do not desync outer string
            i = _scan_ps_code(text, i + 2, segments, stop_at_rparen=True)
            buf.append("\x01")
            continue
        buf.append(ch)
        i += 1
    segments.append(("double-quoted string", "".join(buf)))
    return i


def _scan_ps_expandable_herestring(text: str, start: int, segments: list[tuple[str, str]]) -> int:
    """Scan a PowerShell expandable here-string (@\"...\\n\"@) starting after the opening newline."""
    n = len(text)
    i = start
    buf: list[str] = []
    at_line_start = True
    while i < n:
        if at_line_start and text.startswith('"@', i):
            i += 2
            break
        ch = text[i]
        if ch == "`":
            run_end = i
            while run_end < n and text[run_end] == "`":
                run_end += 1
            run_len = run_end - i
            if run_len >= 3:
                buf.append("`" * run_len)
                i = run_end
                at_line_start = False
                continue
            if run_len == 2:
                buf.append("\x01\x01")
                i = run_end
                at_line_start = False
                continue
            if i + 1 < n and text[i + 1] == '"':
                buf.append("\x01\x01")
                i += 2
                at_line_start = False
                continue
            buf.append("`")
            i += 1
            at_line_start = False
            continue
        buf.append(ch)
        at_line_start = ch == "\n"
        i += 1
    segments.append(("expandable here-string (@\"...\"@)", "".join(buf)))
    return i


def _scan_ps_code(
    text: str,
    start: int,
    segments: list[tuple[str, str]],
    *,
    stop_at_rparen: bool = False,
) -> int:
    """Lex PowerShell code to extract only double-quoted and expandable here-string segments."""
    n = len(text)
    i = start
    paren_depth = 0
    while i < n:
        ch = text[i]
        # Block comment <# ... #>
        if ch == "<" and i + 1 < n and text[i + 1] == "#":
            end_idx = text.find("#>", i + 2)
            i = n if end_idx < 0 else end_idx + 2
            continue
        # Single-line comment # ...
        if ch == "#":
            nl = text.find("\n", i + 1)
            i = n if nl < 0 else nl + 1
            continue
        # Here-strings: @'...\n'@ (literal) or @"...\n"@ (expandable)
        if ch == "@" and i + 1 < n and text[i + 1] in ("'", '"'):
            q = text[i + 1]
            j = i + 2
            while j < n and text[j] in (" ", "\t"):
                j += 1
            if j < n and text[j] == "\r":
                j += 1
            if j < n and text[j] == "\n":
                body_start = j + 1
                if q == "'":
                    # Single-quoted literal here-string: skip completely until line-start '@
                    k = body_start
                    at_ls = True
                    while k < n:
                        if at_ls and text.startswith("'@", k):
                            k += 2
                            break
                        at_ls = text[k] == "\n"
                        k += 1
                    i = k
                    continue
                i = _scan_ps_expandable_herestring(text, body_start, segments)
                continue
        # Single-quoted literal string '...'
        if ch == "'":
            i += 1
            while i < n:
                if text[i] == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        # Double-quoted expandable string "..."
        if ch == '"':
            i = _scan_ps_double_quoted(text, i + 1, segments)
            continue
        if stop_at_rparen:
            if ch == "(":
                paren_depth += 1
            elif ch == ")":
                if paren_depth == 0:
                    return i + 1
                paren_depth -= 1
        i += 1
    return i


def detect_powershell_backtick_risk(command: str) -> tuple[bool, str]:
    """Detect unescaped Markdown backtick spans/code fences inside PowerShell double-quoted strings.

    In PowerShell, backtick (`` ` ``) is the escape character inside ``"..."`` and ``@"..."@``.
    Passing raw Markdown inline code (e.g. `` `auth.mode` ``, `` `README.md` ``, `` `tests/foo.py` ``)
    or triple-backtick code fences inside double-quoted strings silently strips backticks and
    converts `` `a ``/`` `b ``/`` `f ``/`` `n ``/`` `r ``/`` `t `` into control characters.

    Single-quoted literals (``'...'`` / ``@'...'@``), escaped backticks (`` `` ``), and standard
    PowerShell escapes (`` `n ``, `` `t ``, `` `" ``, `` `$ ``) are permitted without false positives.
    """
    if not command or "`" not in command:
        return False, ""

    segments: list[tuple[str, str]] = []
    _scan_ps_code(command, 0, segments)

    for kind, seg in segments:
        if "```" in seg:
            return (
                True,
                f"Blocked PowerShell command containing an unescaped fenced code block (```) inside a {kind}. "
                "PowerShell treats backtick (`) as an escape character inside double-quoted strings and will "
                "silently corrupt Markdown/text. Use single-quoted literals ('...' or @'...'@), double backticks "
                "(``), or write content with write_file and pass --body-file / -F instead.",
            )
        m = _PS_INLINE_CODE_RE.search(seg)
        if m:
            sample = m.group(0)
            if len(sample) > 48:
                sample = sample[:45] + "..."
            return (
                True,
                f"Blocked PowerShell command containing unescaped backticks ({sample}) inside a {kind}. "
                "PowerShell treats backtick (`) as an escape character inside \"...\" and @\"...\"@, which "
                "silently strips backticks or turns `a/`b/`f/`n/`r/`t into control characters. Use single-quoted "
                "literals ('...' or @'...'@), double backticks (``), or write content with write_file and pass "
                "--body-file / -F instead.",
            )
    return False, ""


# ---------------------------------------------------------------------------
# File permissions
# ---------------------------------------------------------------------------


def restrict_file_permissions(path: Path) -> bool:
    """Restrict a sensitive file to owner-only access (icacls on Windows, 0600 on POSIX)."""
    target = Path(path)
    if not target.exists():
        return False
    if IS_WINDOWS:
        user = os.environ.get("USERNAME", "").strip()
        if not user:
            return False
        proc = subprocess.run(
            ["icacls", str(target), "/inheritance:r", "/grant:r", f"{user}:(F)"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        return proc.returncode == 0
    try:
        os.chmod(target, 0o600)
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# System metrics (Win32 ctypes on Windows, /proc + statvfs on Linux)
# ---------------------------------------------------------------------------


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


class _MemStatus(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def _ft_to_int(ft: _FILETIME) -> int:
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


def _macos_cpu_ticks() -> tuple[int, ...]:
    """Read cumulative user/system/idle/nice ticks from Mach, without /proc."""
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    lib.mach_host_self.restype = ctypes.c_uint32
    lib.host_statistics.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    lib.mach_port_deallocate.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    host = lib.mach_host_self()
    ticks = (ctypes.c_uint32 * 4)()
    count = ctypes.c_uint32(4)
    try:
        if lib.host_statistics(host, 3, ctypes.byref(ticks), ctypes.byref(count)) != 0:
            raise OSError("Mach HOST_CPU_LOAD_INFO failed")
        return tuple(ticks)
    finally:
        task = ctypes.c_uint32.in_dll(lib, "mach_task_self_").value
        lib.mach_port_deallocate(task, host)


def cpu_percent() -> float:
    """Return system-wide CPU usage percentage since the previous call."""
    global _LAST_WIN_CPU_TIMES, _LAST_LINUX_CPU_TIMES, _LAST_MACOS_CPU_TIMES
    if IS_MACOS:
        with _CPU_LOCK:
            try:
                current = _macos_cpu_ticks()
            except (OSError, AttributeError, ValueError):
                return 0.0
            previous = _LAST_MACOS_CPU_TIMES
            _LAST_MACOS_CPU_TIMES = current
            if previous is None:
                return 0.0
            delta = [(cur - old) % (2**32) for cur, old in zip(current, previous)]
            total = sum(delta)
            return round(max(0.0, min(100.0, 100 * (1 - delta[2] / total))), 1) if total else 0.0

    if IS_WINDOWS:
        with _CPU_LOCK:
            idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
            if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                return 0.0
            cur = (_ft_to_int(idle), _ft_to_int(kernel), _ft_to_int(user))
            prev = _LAST_WIN_CPU_TIMES
            _LAST_WIN_CPU_TIMES = cur
            if prev is None:
                return 0.0
            d_idle = cur[0] - prev[0]
            d_total = (cur[1] - prev[1]) + (cur[2] - prev[2])
            if d_total <= 0:
                return 0.0
            busy = max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0))
            return round(busy, 1)

    try:
        line = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0]
        parts = [int(x) for x in line.split()[1:]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        total = sum(parts)
    except Exception:
        return 0.0

    with _CPU_LOCK:
        prev = _LAST_LINUX_CPU_TIMES
        _LAST_LINUX_CPU_TIMES = (idle, total)
        if prev is None:
            return 0.0
        d_idle = idle - prev[0]
        d_total = total - prev[1]
        if d_total <= 0:
            return 0.0
        busy = max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0))
        return round(busy, 1)


def memory_info() -> dict[str, Any]:
    """Return RAM usage stats: ram_pct, ram_total_gb, ram_free_gb."""
    if IS_WINDOWS:
        mem = _MemStatus()
        mem.dwLength = ctypes.sizeof(_MemStatus)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem))
        return {
            "ram_pct": int(mem.dwMemoryLoad),
            "ram_total_gb": round(mem.ullTotalPhys / 1024**3, 2),
            "ram_free_gb": round(mem.ullAvailPhys / 1024**3, 2),
        }

    if IS_MACOS:
        try:
            env = {**filter_subprocess_env(), "LC_ALL": "C"}
            total_proc = subprocess.run([find_binary("sysctl") or "/usr/sbin/sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5, env=env, check=True)
            total = int(total_proc.stdout.strip())
            vm = subprocess.run([find_binary("vm_stat") or "/usr/bin/vm_stat"], capture_output=True, text=True, timeout=5, env=env, check=True)
            page_match = re.search(r"page size of (\d+) bytes", vm.stdout)
            if not page_match:
                raise ValueError("vm_stat page size missing")
            page_size = int(page_match.group(1))
            pages = {key.strip(): int(value) for key, value in re.findall(r"^([^:\n]+):\s*(\d+)\.?", vm.stdout, re.MULTILINE)}
            # Inactive and purgeable pages are reclaimable; do not double-count purgeable pages.
            available = min(total, (pages.get("Pages free", 0) + pages.get("Pages inactive", 0) + pages.get("Pages speculative", 0)) * page_size)
            return {"ram_pct": round(100 * (total - available) / total) if total else 0,
                    "ram_total_gb": round(total / 1024**3, 2), "ram_free_gb": round(available / 1024**3, 2)}
        except (OSError, ValueError, subprocess.SubprocessError):
            return {"ram_pct": 0, "ram_total_gb": 0.0, "ram_free_gb": 0.0}

    kb: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if ":" not in line:
                continue
            k, rest = line.split(":", 1)
            toks = rest.strip().split()
            if toks and toks[0].isdigit():
                kb[k.strip()] = int(toks[0])
    except OSError:
        return {"ram_pct": 0, "ram_total_gb": 0.0, "ram_free_gb": 0.0}

    total_kb = kb.get("MemTotal", 0)
    avail_kb = kb.get("MemAvailable")
    if avail_kb is None:
        avail_kb = kb.get("MemFree", 0) + kb.get("Buffers", 0) + kb.get("Cached", 0)
    total_gb = round((total_kb * 1024) / 1024**3, 2)
    free_gb = round((avail_kb * 1024) / 1024**3, 2)
    used_pct = round(((total_kb - avail_kb) / total_kb) * 100) if total_kb > 0 else 0
    return {
        "ram_pct": max(0, min(100, int(used_pct))),
        "ram_total_gb": total_gb,
        "ram_free_gb": free_gb,
    }


def _is_macos_internal_mount(mount: str) -> bool:
    """Return True for macOS internal APFS system volumes that should not surface as user disks.

    macOS mounts synthetic APFS volumes under /System/Volumes (VM, Preboot, Update,
    xarts, iSCPreboot, Hardware) plus the hidden /Volumes/Recovery. These share the
    container with "/" and only add noise to the Dashboard disk card.
    """
    m = mount.rstrip("/") or "/"
    if m.startswith("/System/Volumes/"):
        return True
    return m in ("/Volumes/Recovery", "/System/Volumes")


def disk_info() -> dict[str, dict[str, Any]]:
    """Return disk usage stats keyed by drive letter (Windows) or mount point (Linux)."""
    disks: dict[str, dict[str, Any]] = {}
    if IS_WINDOWS:
        for drive in ("C:\\", "D:\\", "E:\\"):
            if os.path.exists(drive):
                try:
                    du = shutil.disk_usage(drive)
                    disks[drive[0]] = {
                        "total_gb": round(du.total / 1024**3, 1),
                        "free_gb": round(du.free / 1024**3, 1),
                        "used_pct": round((du.used / du.total) * 100, 1) if du.total else 0.0,
                    }
                except OSError:
                    pass
        return disks

    mounts = ["/", "/home", "/data"]
    if IS_MACOS:
        mounts = ["/"]
        try:
            proc = subprocess.run([find_binary("mount") or "/sbin/mount"], capture_output=True, text=True, timeout=5)
            if proc.returncode == 0:
                mounts.extend(m.group(1) for m in re.finditer(r"^.+? on (.+) \(([^,\s)]+)[^\n]*\)$", proc.stdout, re.MULTILINE)
                              if m.group(2) not in ("devfs", "autofs", "fdesc", "procfs")
                              and not _is_macos_internal_mount(m.group(1)))
        except (OSError, subprocess.SubprocessError):
            try:
                mounts.extend(str(p) for p in Path("/Volumes").iterdir() if p.is_dir())
            except OSError:
                pass
    seen_devs: set[int] = set()
    for mount in mounts:
        if os.path.exists(mount):
            try:
                st = os.stat(mount)
                if st.st_dev in seen_devs:
                    continue
                seen_devs.add(st.st_dev)
                du = shutil.disk_usage(mount)
                disks[mount] = {
                    "total_gb": round(du.total / 1024**3, 1),
                    "free_gb": round(du.free / 1024**3, 1),
                    "used_pct": round((du.used / du.total) * 100, 1) if du.total else 0.0,
                }
            except OSError:
                pass
    return disks


def collect_system_sample() -> dict[str, Any]:
    """Collect a single system telemetry snapshot compatible with admin.py SSE."""
    mem = memory_info()
    return {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "cpu_pct": cpu_percent(),
        "ram_pct": mem["ram_pct"],
        "ram_total_gb": mem["ram_total_gb"],
        "ram_free_gb": mem["ram_free_gb"],
        "disks": disk_info(),
    }


# ---------------------------------------------------------------------------
# Process management
# ---------------------------------------------------------------------------


def pid_exists(pid: int) -> bool:
    """Return True if a process with `pid` is currently alive."""
    if pid <= 0:
        return False
    if IS_WINDOWS:
        k32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            k32.CloseHandle(handle)

    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def terminate_pid(pid: int, *, force: bool = False) -> tuple[bool, str]:
    """Terminate a process (and its process tree/group when supported)."""
    if pid <= 0:
        return False, "Invalid PID"
    if IS_WINDOWS:
        cmd = ["taskkill", "/PID", str(pid), "/T"]
        if force:
            cmd.append("/F")
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        msg = (proc.stdout or proc.stderr or "").strip()
        return proc.returncode == 0, msg or f"exit={proc.returncode}"

    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, sig)
        except Exception:
            os.kill(pid, sig)
        return True, f"Sent {sig.name} to PID {pid}"
    except ProcessLookupError:
        return False, f"Process {pid} not found"
    except Exception as exc:
        return False, str(exc)


def list_processes(name_filter: str = "", limit: int = 40) -> list[dict[str, Any]]:
    """Return running processes as [{"pid", "name", "mem_kb", "cmd"}]."""
    needle = name_filter.strip().lower()
    cap = max(1, min(int(limit), 200))
    out: list[dict[str, Any]] = []

    if IS_WINDOWS:
        proc = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode != 0:
            return []
        reader = csv.reader(io.StringIO(proc.stdout))
        for row in reader:
            if len(row) < 5:
                continue
            name, pid_s, _sess, _snum, mem_s = row[0], row[1], row[2], row[3], row[4]
            if needle and needle not in name.lower():
                continue
            try:
                pid = int(pid_s)
            except ValueError:
                continue
            digits = "".join(ch for ch in mem_s if ch.isdigit())
            mem_kb = int(digits) if digits else 0
            out.append({"pid": pid, "name": name, "mem_kb": mem_kb, "cmd": name})
            if len(out) >= cap:
                break
        return out

    proc = subprocess.run(
        ["ps", "-eo", "pid=,comm=,rss=,args="],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    if proc.returncode != 0:
        return []
    for raw in proc.stdout.splitlines():
        parts = raw.strip().split(None, 3)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            mem_kb = int(parts[2])
        except ValueError:
            continue
        name = parts[1]
        cmd = parts[3] if len(parts) > 3 else name
        if needle and needle not in name.lower() and needle not in cmd.lower():
            continue
        out.append({"pid": pid, "name": name, "mem_kb": mem_kb, "cmd": cmd})
        if len(out) >= cap:
            break
    return out


# ---------------------------------------------------------------------------
# Window & application control
# ---------------------------------------------------------------------------


def _run_macos_script(script: str, *args: str, javascript: bool = False) -> subprocess.CompletedProcess:
    """Pass all dynamic values as argv, never executable AppleScript/JXA source."""
    command = [find_binary("osascript") or "/usr/bin/osascript"]
    if javascript:
        command.extend(["-l", "JavaScript"])
    return subprocess.run([*command, "-e", script, "--", *map(str, args)], capture_output=True, text=True, timeout=15, env=gui_env())


def _macos_window_action(window: dict[str, Any], action: str, *values: int) -> tuple[bool, str]:
    # PID + index identify the window; verify its title again in case the window list changed.
    script = '''on run argv
        set processID to (item 1 of argv) as integer
        set windowIndex to (item 2 of argv) as integer
        set expectedTitle to item 3 of argv
        set operation to item 4 of argv
        tell application "System Events"
            set p to first application process whose unix id is processID
            tell p
                set w to window windowIndex
                if name of w is not expectedTitle then error "Window changed; retry the operation"
                if operation is "focus" then
                    set value of attribute "AXMinimized" of w to false
                    set frontmost to true
                    perform action "AXRaise" of w
                else if operation is "close" then
                    click (first button of w whose subrole is "AXCloseButton")
                else if operation is "resize" then
                    set position of w to {(item 5 of argv) as integer, (item 6 of argv) as integer}
                    set size of w to {(item 7 of argv) as integer, (item 8 of argv) as integer}
                else if operation is "minimize" then
                    set value of attribute "AXMinimized" of w to true
                else if operation is "maximize" then
                    set value of attribute "AXMinimized" of w to false
                    set value of attribute "AXFullScreen" of w to true
                else if operation is "restore" then
                    set value of attribute "AXMinimized" of w to false
                    if exists attribute "AXFullScreen" of w then set value of attribute "AXFullScreen" of w to false
                else
                    error "Unsupported window operation"
                end if
            end tell
        end tell
    end run'''
    try:
        proc = _run_macos_script(script, window["_pid"], window["_index"], window["title"], action, *values)
        if proc.returncode == 0:
            return True, f"{action} {window['title']!r}"
        return False, (proc.stderr or proc.stdout or "macOS window operation failed (check Accessibility permission)").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"macOS window operation failed (check Accessibility permission): {exc}"


def list_windows() -> list[dict[str, Any]]:
    """Return top-level windows; macOS requires Accessibility permission."""
    wins: list[dict[str, Any]] = []
    if IS_MACOS:
        script = '''function run(argv) {
            const se = Application('System Events');
            const rows = [];
            const processes = se.applicationProcesses.whose({backgroundOnly: false})();
            processes.forEach(function(p) {
                try {
                    const pid = p.unixId();
                    const windows = p.windows();
                    windows.forEach(function(w, i) {
                        try {
                            const title = w.name() || '';
                            const xy = w.position(), wh = w.size();
                            if (title) rows.push({id: String(pid) + ':' + (i+1), title: title,
                                left: xy[0], top: xy[1], width: wh[0], height: wh[1],
                                _pid: pid, _index: i+1});
                        } catch (e) {}
                    });
                } catch (e) {}
            });
            return JSON.stringify(rows);
        }'''
        try:
            proc = _run_macos_script(script, javascript=True)
            if proc.returncode == 0:
                return json.loads(proc.stdout or "[]")
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        return []
    if IS_WINDOWS:
        try:
            import pygetwindow as gw
        except ImportError:
            return []
        for w in gw.getAllWindows():
            title = (w.title or "").strip()
            if not title:
                continue
            wins.append(
                {
                    "id": str(getattr(w, "_hWnd", "")),
                    "title": title,
                    "left": int(getattr(w, "left", 0)),
                    "top": int(getattr(w, "top", 0)),
                    "width": int(getattr(w, "width", 0)),
                    "height": int(getattr(w, "height", 0)),
                    "_obj": w,
                }
            )
        return wins

    wmctrl = shutil.which("wmctrl")
    if not wmctrl:
        return []
    info = detect_display_env()
    if info["session_type"] == "headless":
        return []
    try:
        proc = subprocess.run(
            [wmctrl, "-lG"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            env=gui_env(),
        )
        if proc.returncode != 0:
            return []
        for line in proc.stdout.splitlines():
            parts = line.split(None, 7)
            if len(parts) < 8:
                continue
            wid, _desk, x, y, w, h, _host, title = parts
            title = title.strip()
            if not title:
                continue
            try:
                wins.append(
                    {
                        "id": wid,
                        "title": title,
                        "left": int(x),
                        "top": int(y),
                        "width": int(w),
                        "height": int(h),
                    }
                )
            except ValueError:
                continue
    except Exception:
        return []
    return wins


def open_apps_summary(limit: int = 40) -> list[str]:
    """Return deduplicated list of open application labels for dashboard UI."""
    seen: list[str] = []
    for w in list_windows():
        title = (w.get("title") or "").strip()
        if len(title) < 2:
            continue
        app_label = title.split(" - ")[-1].strip() if " - " in title else title
        if app_label and app_label not in seen:
            seen.append(app_label)
            if len(seen) >= limit:
                break
    return seen


def _find_window(title_filter: str) -> dict[str, Any] | None:
    needle = title_filter.lower().strip()
    for w in list_windows():
        if needle in (w.get("title") or "").lower():
            return w
    return None


def focus_window(title_filter: str) -> tuple[bool, str]:
    """Focus/activate a window whose title contains `title_filter`."""
    w = _find_window(title_filter)
    if not w:
        return False, f"No window matching {title_filter!r}"
    if IS_MACOS:
        return _macos_window_action(w, "focus")
    if IS_WINDOWS:
        obj = w["_obj"]
        try:
            if obj.isMinimized:
                obj.restore()
            obj.activate()
            return True, f"Focused {w['title']!r}"
        except Exception as exc:
            return False, str(exc)

    wmctrl = shutil.which("wmctrl")
    if not wmctrl:
        return False, "wmctrl is not installed on Linux"
    proc = subprocess.run([wmctrl, "-ia", w["id"]], capture_output=True, text=True, timeout=5, env=gui_env())
    if proc.returncode == 0:
        return True, f"Focused {w['title']!r}"
    return False, (proc.stderr or proc.stdout or "Failed to focus window").strip()


def close_window(title_filter: str) -> tuple[bool, str]:
    """Close a window whose title contains `title_filter`."""
    w = _find_window(title_filter)
    if not w:
        return False, f"No window matching {title_filter!r}"
    if IS_MACOS:
        return _macos_window_action(w, "close")
    if IS_WINDOWS:
        try:
            w["_obj"].close()
            return True, f"Closed {w['title']!r}"
        except Exception as exc:
            return False, str(exc)

    wmctrl = shutil.which("wmctrl")
    if not wmctrl:
        return False, "wmctrl is not installed on Linux"
    proc = subprocess.run([wmctrl, "-ic", w["id"]], capture_output=True, text=True, timeout=5, env=gui_env())
    if proc.returncode == 0:
        return True, f"Closed {w['title']!r}"
    return False, (proc.stderr or proc.stdout or "Failed to close window").strip()


def resize_move_window(
    title_filter: str,
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
) -> tuple[bool, str]:
    """Move and/or resize a window whose title contains `title_filter`."""
    w = _find_window(title_filter)
    if not w:
        return False, f"No window matching {title_filter!r}"
    nx = w["left"] if x is None else int(x)
    ny = w["top"] if y is None else int(y)
    nw = w["width"] if width is None else int(width)
    nh = w["height"] if height is None else int(height)

    if IS_MACOS:
        return _macos_window_action(w, "resize", nx, ny, nw, nh)
    if IS_WINDOWS:
        obj = w["_obj"]
        try:
            if obj.isMinimized or obj.isMaximized:
                obj.restore()
            if x is not None or y is not None:
                obj.moveTo(nx, ny)
            if width is not None or height is not None:
                obj.resizeTo(nw, nh)
            return True, f"Moved/resized {w['title']!r} -> ({nx},{ny}) {nw}x{nh}"
        except Exception as exc:
            return False, str(exc)

    wmctrl = shutil.which("wmctrl")
    if not wmctrl:
        return False, "wmctrl is not installed on Linux"
    subprocess.run(
        [wmctrl, "-ir", w["id"], "-b", "remove,maximized_vert,maximized_horz"],
        capture_output=True,
        timeout=5,
        env=gui_env(),
    )
    proc = subprocess.run(
        [wmctrl, "-ir", w["id"], "-e", f"0,{nx},{ny},{nw},{nh}"],
        capture_output=True,
        text=True,
        timeout=5,
        env=gui_env(),
    )
    if proc.returncode == 0:
        return True, f"Moved/resized {w['title']!r} -> ({nx},{ny}) {nw}x{nh}"
    return False, (proc.stderr or proc.stdout or "Failed to move/resize window").strip()


def set_window_state(title_filter: str, state: str) -> tuple[bool, str]:
    """Change window state: 'minimize', 'maximize', or 'restore'."""
    w = _find_window(title_filter)
    if not w:
        return False, f"No window matching {title_filter!r}"
    st = state.lower().strip()

    if IS_MACOS:
        if st not in ("minimize", "maximize", "restore"):
            return False, f"Unsupported window state: {state!r}"
        # AXFullScreen gives idempotent maximize/restore (apps must support native fullscreen).
        return _macos_window_action(w, st)
    if IS_WINDOWS:
        obj = w["_obj"]
        try:
            if st == "minimize":
                obj.minimize()
            elif st == "maximize":
                obj.maximize()
            else:
                obj.restore()
            return True, f"{st} {w['title']!r}"
        except Exception as exc:
            return False, str(exc)

    wmctrl = shutil.which("wmctrl")
    env = gui_env()
    if st == "minimize":
        xdotool = shutil.which("xdotool")
        if xdotool:
            dec_id = str(int(w["id"], 16)) if str(w["id"]).startswith("0x") else str(w["id"])
            proc = subprocess.run([xdotool, "windowminimize", dec_id], capture_output=True, text=True, timeout=5, env=env)
            if proc.returncode == 0:
                return True, f"minimize {w['title']!r}"
        return False, "xdotool is required to minimize windows on Linux X11"
    if not wmctrl:
        return False, "wmctrl is not installed on Linux"
    action = "add,maximized_vert,maximized_horz" if st == "maximize" else "remove,maximized_vert,maximized_horz"
    proc = subprocess.run([wmctrl, "-ir", w["id"], "-b", action], capture_output=True, text=True, timeout=5, env=env)
    if proc.returncode == 0:
        return True, f"{st} {w['title']!r}"
    return False, (proc.stderr or proc.stdout or f"Failed to {st}").strip()


def open_application(target: str, arguments: list[str] | None = None) -> tuple[bool, str]:
    """Launch an application executable or open a file/URL safely without shell=True."""
    target = target.strip()
    if not target:
        return False, "Target cannot be empty"
    if IS_MACOS:
        args = list(arguments or [])
        resolved = find_binary(target)
        try:
            if resolved:
                subprocess.Popen([resolved, *args], env=gui_env(), start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True, f"Launched {target}"
            is_app = target.lower().endswith(".app") or (not Path(target).exists() and "/" not in target and ":" not in target)
            command = [find_binary("open") or "/usr/bin/open"]
            if is_app:
                command.extend(["-a", target])
                if args:
                    command.extend(["--args", *args])
            else:
                if args:
                    return False, "Arguments are supported only for executables or macOS applications"
                command.extend(["--", target])
            proc = subprocess.run(command, capture_output=True, text=True, timeout=10, env=gui_env())
            return (True, f"Opened {target} via open") if proc.returncode == 0 else (False, (proc.stderr or proc.stdout or "open failed").strip())
        except (OSError, subprocess.SubprocessError) as exc:
            return False, str(exc)
    if IS_WINDOWS:
        resolved = shutil.which(target)
        if resolved:
            subprocess.Popen([resolved], creationflags=CREATE_NO_WINDOW)
            return True, f"Launched {resolved}"
        os.startfile(target)  # noqa: S606
        return True, f"Opened {target}"

    env = gui_env()
    resolved = shutil.which(target)
    if resolved:
        subprocess.Popen([resolved], env=env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, f"Launched {resolved}"
    xdg = shutil.which("xdg-open")
    if xdg:
        subprocess.Popen([xdg, target], env=env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, f"Opened {target} via xdg-open"
    return False, f"Application not found: {target!r} (and xdg-open is unavailable)"


def active_window_title() -> str:
    """Return the title of the currently focused desktop window, or empty string."""
    if IS_MACOS:
        try:
            proc = _run_macos_script('''tell application "System Events"
                set p to first application process whose frontmost is true
                if (count windows of p) is 0 then return ""
                return name of front window of p
            end tell''')
            return proc.stdout.strip() if proc.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""
    if IS_WINDOWS:
        try:
            import pygetwindow as gw

            win = gw.getActiveWindow()
            return (win.title or "") if win else ""
        except Exception:
            return ""

    info = detect_display_env()
    if info["session_type"] == "headless":
        return ""
    env = gui_env()

    xdotool = shutil.which("xdotool")
    if xdotool:
        try:
            p = subprocess.run([xdotool, "getactivewindow", "getwindowname"], capture_output=True, text=True, timeout=3, env=env)
            if p.returncode == 0 and p.stdout.strip():
                return p.stdout.strip()
        except Exception:
            pass

    xprop = shutil.which("xprop")
    if xprop:
        try:
            p = subprocess.run([xprop, "-root", "_NET_ACTIVE_WINDOW"], capture_output=True, text=True, timeout=3, env=env)
            m = re.search(r"0x[0-9a-fA-F]+", p.stdout or "")
            if m and m.group(0) != "0x0":
                wid = m.group(0)
                p2 = subprocess.run([xprop, "-id", wid, "_NET_WM_NAME", "WM_NAME"], capture_output=True, text=True, timeout=3, env=env)
                for line in (p2.stdout or "").splitlines():
                    qm = re.search(r'=\s*"(.*)"\s*$', line)
                    if qm:
                        return qm.group(1)
        except Exception:
            pass
    return ""


def _macos_monitor_rects() -> list[tuple[int, int, int, int]]:
    """Quartz bounds use logical desktop coordinates (including negative origins)."""
    class Point(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    class Size(ctypes.Structure):
        _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

    class Rect(ctypes.Structure):
        _fields_ = [("origin", Point), ("size", Size)]

    quartz = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    quartz.CGGetActiveDisplayList.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32)]
    quartz.CGDisplayBounds.argtypes = [ctypes.c_uint32]
    quartz.CGDisplayBounds.restype = Rect
    displays = (ctypes.c_uint32 * 32)()
    count = ctypes.c_uint32()
    if quartz.CGGetActiveDisplayList(32, displays, ctypes.byref(count)) != 0:
        return []
    rects = []
    for display in displays[:count.value]:
        r = quartz.CGDisplayBounds(display)
        rects.append((int(r.origin.x), int(r.origin.y), int(r.origin.x + r.size.width), int(r.origin.y + r.size.height)))
    return rects


def list_monitors() -> list[tuple[int, int, int, int]]:
    """Return list of (left, top, right, bottom) rectangles for connected monitors."""
    if IS_MACOS:
        try:
            return _macos_monitor_rects()
        except (OSError, AttributeError):
            return []
    if IS_WINDOWS:
        from ctypes import wintypes

        monitors: list[tuple[int, int, int, int]] = []

        class _RECT(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_long),
                ("top", ctypes.c_long),
                ("right", ctypes.c_long),
                ("bottom", ctypes.c_long),
            ]

        cb_type = ctypes.WINFUNCTYPE(ctypes.c_int, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(_RECT), wintypes.LPARAM)

        def _cb(_hmon, _hdc, lprect, _lparam):
            r = lprect.contents
            monitors.append((r.left, r.top, r.right, r.bottom))
            return 1

        ctypes.windll.user32.EnumDisplayMonitors(0, 0, cb_type(_cb), 0)
        return monitors

    xrandr = shutil.which("xrandr")
    if not xrandr:
        return []
    info = detect_display_env()
    if info["session_type"] == "headless":
        return []
    try:
        proc = subprocess.run([xrandr, "--query"], capture_output=True, text=True, timeout=5, env=gui_env())
        if proc.returncode != 0:
            return []
        mons: list[tuple[int, int, int, int]] = []
        for line in proc.stdout.splitlines():
            if " connected" not in line:
                continue
            m = re.search(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", line)
            if m:
                w, h, x, y = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
                mons.append((x, y, x + w, y + h))
        return mons
    except Exception:
        return []


def take_screenshot_pil(*, bbox: tuple[int, int, int, int] | None = None, all_screens: bool = False):
    """Capture desktop screenshot as a PIL.Image, supporting Windows & Linux (Wayland/X11)."""
    from PIL import Image as PILImage
    from PIL import ImageGrab

    if IS_WINDOWS:
        return ImageGrab.grab(bbox=bbox, all_screens=all_screens)
    if IS_MACOS:
        capture = find_binary("screencapture")
        if not capture:
            return ImageGrab.grab(bbox=bbox)
        region = bbox
        if all_screens and region is None:
            monitors = list_monitors()
            if not monitors:
                raise RuntimeError("No active macOS displays available")
            region = (min(m[0] for m in monitors), min(m[1] for m in monitors), max(m[2] for m in monitors), max(m[3] for m in monitors))
        with tempfile.TemporaryDirectory(prefix="gpa-screenshot-") as td:
            output = Path(td) / "screen.png"
            command = [capture, "-x", "-t", "png"]
            if region is not None:
                x, y, right, bottom = map(int, region)
                if right <= x or bottom <= y:
                    raise ValueError("Screenshot bbox must have positive width and height")
                command.extend(["-R", f"{x},{y},{right-x},{bottom-y}"])
            else:
                command.append("-m")
            command.append(str(output))
            proc = subprocess.run(command, capture_output=True, text=True, timeout=15, env=gui_env())
            if proc.returncode != 0 or not output.is_file():
                raise RuntimeError("macOS screenshot failed; grant Screen Recording permission to the host terminal/Python in System Settings. " + (proc.stderr or "").strip())
            with PILImage.open(output) as image:
                return image.copy()

    info = ensure_display_env()
    if info["session_type"] == "headless":
        raise RuntimeError("No graphical display (X11/Wayland) available for screenshot capture.")
    env = gui_env()

    def _maybe_crop(img):
        if bbox is not None:
            return img.crop(bbox)
        return img

    # Wayland: grim
    if info["session_type"] == "wayland":
        grim = shutil.which("grim")
        if grim:
            fd, tmp = tempfile.mkstemp(suffix=".png")
            os.close(fd)
            try:
                cmd = [grim]
                if bbox is not None:
                    rx, ry, rr, rb = bbox
                    cmd.extend(["-g", f"{rx},{ry} {max(1, rr - rx)}x{max(1, rb - ry)}"])
                cmd.append(tmp)
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10, env=env)
                if proc.returncode == 0 and Path(tmp).exists():
                    with PILImage.open(tmp) as im:
                        return im.copy()
            finally:
                Path(tmp).unlink(missing_ok=True)

    # X11: scrot
    scrot = shutil.which("scrot")
    if scrot:
        fd, tmp = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        Path(tmp).unlink(missing_ok=True)
        try:
            proc = subprocess.run([scrot, tmp], capture_output=True, text=True, timeout=10, env=env)
            if proc.returncode == 0 and Path(tmp).exists():
                with PILImage.open(tmp) as im:
                    return _maybe_crop(im.copy())
        finally:
            Path(tmp).unlink(missing_ok=True)

    # PIL ImageGrab with explicit X display
    try:
        return ImageGrab.grab(bbox=bbox, xdisplay=env.get("DISPLAY") or None)
    except Exception:
        pass

    # Fallback: pyautogui screenshot
    try:
        import pyautogui

        img = pyautogui.screenshot()
        return _maybe_crop(img)
    except Exception as exc:
        raise RuntimeError(f"Failed to capture Linux screenshot (tried grim/scrot/ImageGrab/pyautogui): {exc}") from exc


# ---------------------------------------------------------------------------
# Autostart (Windows Startup shortcut | Linux systemd --user / XDG desktop)
# ---------------------------------------------------------------------------


def _windows_autostart_path() -> Path:
    appdata = os.environ.get("APPDATA", "") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "Gemini PC Agent.lnk"


def _macos_launchd_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / "com.gemini-pc-agent.watchdog.plist"


def build_macos_launchd_plist(base_dir: Path, python_exe: Path | None = None) -> str:
    """Build a per-user login agent. Dynamic paths are argv, not shell source.

    Installation/removal only affects the next login: never bootstrap, bootout,
    unload, kickstart, or stop an existing watchdog from an autostart toggle.
    """
    base = Path(base_dir).resolve()
    python = Path(python_exe) if python_exe is not None else venv_python(base)
    data = {
        "Label": "com.gemini-pc-agent.watchdog",
        "ProgramArguments": ["/bin/sh", "-c", '"$1" "$2" --sync-runtime && exec "$1" "$2"',
                             "gemini-pc-agent", str(python), str(base / "watchdog.py")],
        "WorkingDirectory": str(base),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "LimitLoadToSessionType": "Aqua",
        "ProcessType": "Background",
        "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
        "StandardOutPath": str(base / "logs" / "launchd-watchdog.log"),
        "StandardErrorPath": str(base / "logs" / "launchd-watchdog-error.log"),
    }
    return plistlib.dumps(data, fmt=plistlib.FMT_XML, sort_keys=False).decode("utf-8")


def _linux_has_systemd_user() -> bool:
    if not shutil.which("systemctl"):
        return False
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "show-environment"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _linux_systemd_unit_path() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / "gemini-pc-agent.service"


def _linux_xdg_autostart_path() -> Path:
    return Path.home() / ".config" / "autostart" / "gemini-pc-agent.desktop"


def _systemd_quote(value: str | Path) -> str:
    """Quote a filesystem path for systemd ExecStart / WorkingDirectory directives."""
    raw = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{raw}"'


def _atomic_write_utf8(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass


def build_linux_systemd_unit(base_dir: Path, python_exe: Path | None = None) -> str:
    """Build user-systemd unit content with quoted paths and pre-start runtime.json sync."""
    base = Path(base_dir).resolve()
    py = Path(python_exe) if python_exe is not None else venv_python(base, windowed=False)
    wd_script = base / "watchdog.py"
    return (
        "[Unit]\n"
        "Description=Gemini PC Agent Watchdog\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={_systemd_quote(base)}\n"
        f"ExecStartPre={_systemd_quote(py)} {_systemd_quote(wd_script)} --sync-runtime\n"
        f"ExecStart={_systemd_quote(py)} {_systemd_quote(wd_script)}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def build_linux_xdg_desktop(base_dir: Path, python_exe: Path | None = None) -> str:
    """Build XDG desktop autostart entry with quoted paths and runtime.json sync."""
    base = Path(base_dir).resolve()
    start_sh = base / "start.sh"
    if start_sh.exists():
        exec_line = f"/usr/bin/env bash {_systemd_quote(start_sh)}"
    else:
        py = Path(python_exe) if python_exe is not None else venv_python(base, windowed=False)
        wd_script = base / "watchdog.py"
        exec_line = (
            f'/bin/sh -c "{str(py)} {str(wd_script)} --sync-runtime && '
            f'exec {str(py)} {str(wd_script)}"'
        )
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Gemini PC Agent\n"
        f"Exec={exec_line}\n"
        f"Path={str(base)}\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
    )


def linux_linger_status(user: str | None = None) -> str:
    """Read-only check of systemd user linger state ('yes' | 'no' | 'unknown')."""
    if IS_WINDOWS or not shutil.which("loginctl"):
        return "unknown"
    target_user = user or os.environ.get("USER", "").strip()
    cmd = ["loginctl", "show-user"]
    if target_user:
        cmd.append(target_user)
    cmd.extend(["-p", "Linger", "--value"])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if proc.returncode == 0:
            val = proc.stdout.strip().lower()
            if val in ("yes", "no"):
                return val
    except Exception:
        pass
    return "unknown"


def autostart_status(base_dir: Path) -> dict[str, Any]:
    """Return {"enabled": bool, "path": str, "backend": str, ...} for current OS."""
    if IS_WINDOWS:
        p = _windows_autostart_path()
        return {"enabled": p.exists(), "path": str(p), "backend": "windows_startup"}
    if IS_MACOS:
        path = _macos_launchd_path()
        enabled = False
        error = ""
        if path.exists():
            try:
                data = plistlib.loads(path.read_bytes())
                if not isinstance(data, dict):
                    raise ValueError("LaunchAgent must be a plist dictionary")
                enabled = data.get("Label") == "com.gemini-pc-agent.watchdog" and not data.get("Disabled", False)
            except (OSError, ValueError, plistlib.InvalidFileException) as exc:
                error = f"Invalid LaunchAgent: {exc}"
        return {"enabled": enabled, "path": str(path), "backend": "launchd", "error": error,
                "note": "Login autostart; changes take effect next login. Running services are untouched."}

    unit = _linux_systemd_unit_path()
    wants = Path.home() / ".config" / "systemd" / "user" / "default.target.wants" / "gemini-pc-agent.service"
    if _linux_has_systemd_user():
        enabled = False
        try:
            proc = subprocess.run(
                ["systemctl", "--user", "is-enabled", "gemini-pc-agent.service"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            enabled = proc.returncode == 0 and proc.stdout.strip() == "enabled"
        except Exception:
            enabled = unit.exists() and wants.exists()
        return {
            "enabled": enabled,
            "path": str(unit),
            "backend": "systemd_user",
            "linger": linux_linger_status(),
        }

    desktop = _linux_xdg_autostart_path()
    return {"enabled": desktop.exists(), "path": str(desktop), "backend": "xdg_autostart"}


def set_autostart(base_dir: Path, enabled: bool) -> dict[str, Any]:
    """Enable or disable OS login autostart cleanly without stopping active services."""
    base = Path(base_dir).resolve()
    if IS_MACOS:
        path = _macos_launchd_path()
        try:
            if enabled:
                (base / "logs").mkdir(parents=True, exist_ok=True)
                _atomic_write_utf8(path, build_macos_launchd_plist(base))
            else:
                path.unlink(missing_ok=True)
        except OSError as exc:
            return {**autostart_status(base), "ok": False, "error": str(exc)}
        status = autostart_status(base)
        return {**status, "ok": status["enabled"] == enabled}
    if IS_WINDOWS:
        script = str(base / "install-autostart.ps1")
        flag = "-Install" if enabled else "-Uninstall"
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script, flag],
            cwd=str(base),
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=CREATE_NO_WINDOW,
        )
        st = autostart_status(base)
        ok = proc.returncode == 0 and st["enabled"] == enabled
        err = "" if ok else (proc.stderr or proc.stdout or "Failed to update Windows autostart").strip()
        return {"ok": ok, "error": err, **st}

    if _linux_has_systemd_user():
        unit = _linux_systemd_unit_path()
        unit.parent.mkdir(parents=True, exist_ok=True)
        if enabled:
            content = build_linux_systemd_unit(base)
            _atomic_write_utf8(unit, content)
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=10)
            proc = subprocess.run(
                ["systemctl", "--user", "enable", "gemini-pc-agent.service"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            st = autostart_status(base)
            return {
                "ok": proc.returncode == 0 and bool(st["enabled"]),
                "error": proc.stderr.strip(),
                "note": "Autostart enabled; active running services were untouched.",
                **st,
            }
        else:
            # Never pass --now and never invoke stop: disabling autostart must not interrupt live sessions.
            subprocess.run(
                ["systemctl", "--user", "disable", "gemini-pc-agent.service"],
                capture_output=True,
                timeout=10,
            )
            if unit.exists():
                unit.unlink()
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=10)
            st = autostart_status(base)
            return {
                "ok": not st["enabled"],
                "error": "",
                "note": "Autostart disabled; active services and runtime data were preserved.",
                **st,
            }

    desktop = _linux_xdg_autostart_path()
    desktop.parent.mkdir(parents=True, exist_ok=True)
    if enabled:
        _atomic_write_utf8(desktop, build_linux_xdg_desktop(base))
    elif desktop.exists():
        desktop.unlink()
    st = autostart_status(base)
    return {"ok": st["enabled"] == enabled, "error": "", **st}


# ---------------------------------------------------------------------------
# OS-aware security defaults
# ---------------------------------------------------------------------------


def default_path_denylist() -> list[str]:
    """Return sensible default sensitive paths for the current OS."""
    if IS_WINDOWS:
        return [
            "C:\\Windows\\System32",
            "C:\\Program Files",
            "C:\\Program Files (x86)",
            ".git",
            ".ssh",
            "secret-token.txt",
            "admin-token.txt",
            "admin-totp.txt",
            "WSA-Data",
        ]
    macos_paths = [
        "/System", "/Library/Keychains", str(Path.home() / "Library" / "Keychains"),
        "/private/etc/shadow", "/private/etc/master.passwd", "/etc/master.passwd",
        "/private/etc/sudoers", "/private/etc/sudoers.d", "/private/var/db/dslocal",
        "/private/var/db/SystemPolicyConfiguration", "/Library/Application Support/com.apple.TCC",
        str(Path.home() / "Library" / "Application Support" / "com.apple.TCC"),
    ] if IS_MACOS else []
    return macos_paths + [
        "/etc/shadow",
        "/etc/gshadow",
        "/etc/sudoers",
        "/etc/sudoers.d",
        "/boot",
        "/proc",
        "/sys",
        "/dev",
        ".git",
        ".ssh",
        "secret-token.txt",
        "admin-token.txt",
        "admin-totp.txt",
    ]


def default_command_denylist_regex() -> list[str]:
    """Return cross-platform destructive shell command regex patterns."""
    macos_patterns = [
        r"(?i)\bdiskutil\s+(?:eraseDisk|eraseVolume|partitionDisk|secureErase|zeroDisk|resetFusion)\b",
        r"(?i)\bdiskutil\s+apfs\s+(?:deleteContainer|deleteVolume|eraseVolume)\b",
        r"(?i)\basr\s+(?:restore|erase)\b",
        r"(?i)\b(?:newfs|newfs_apfs|newfs_hfs)\b",
    ] if IS_MACOS else []
    return macos_patterns + [
        # Windows destructive patterns
        r"(?i)\bdiskpart\b",
        r"(?i)\bcipher\s+/w",
        r"(?i)\bformat\s+[a-z]:",
        r"(?i)Remove-Item\b.*-Recurse\b.*[a-z]:\\($|\s|[\"'])",
        # Linux destructive patterns
        r"(?i)\brm\s+(-[a-zA-Z]*r[a-zA-Z]*f|-[a-zA-Z]*f[a-zA-Z]*r|--recursive\s+--force)\s+(/($|\s|\"|')|/\*)",
        r"(?i)\bmkfs(\.[a-z0-9]+)?\b",
        r"(?i)\bdd\b.*\bof=/dev/",
        r"(?i)\bchmod\s+(-R\s+)?777\s+/($|\s)",
        r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:",
    ]