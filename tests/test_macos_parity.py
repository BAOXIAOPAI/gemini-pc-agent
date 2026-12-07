"""macOS parity regressions. All desktop/power/autostart operations are mocked.

Run: .venv/bin/python -m unittest tests.test_macos_parity tests.test_macos_tools tests.test_macos_operations -v
Native read-only metrics are additionally exercised by test_platform_os.py.
"""
from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import capabilities
import platform_os as pos


def result(output="", code=0, error=""):
    return subprocess.CompletedProcess([], code, output, error)


class MacOSParityTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.multiple(pos, IS_WINDOWS=False, IS_LINUX=False, IS_MACOS=True))

    def test_display_ignores_x11_and_wayland_environment(self):
        with mock.patch.dict(os.environ, {"DISPLAY": ":9", "WAYLAND_DISPLAY": "wayland-5", "XDG_SESSION_TYPE": "x11"}):
            self.assertEqual(pos.detect_display_env(), {"session_type": "macos", "display": "", "wayland_display": ""})
            self.assertEqual(pos.ensure_display_env()["session_type"], "macos")

    def test_shell_default_and_supported_shells(self):
        self.assertEqual(pos.default_shell(), "zsh")
        with mock.patch.object(pos, "find_binary", side_effect=lambda n: "/bin/" + n):
            for requested, normalized in ((None, "zsh"), ("zsh", "zsh"), ("bash", "bash"), ("sh", "sh")):
                with self.subTest(shell=requested):
                    command = 'printf "%s" "quotes; $dollar"'
                    argv, name = pos.build_shell_argv(command, requested)
                    self.assertEqual(name, normalized)
                    self.assertEqual(argv, ["/bin/" + normalized, "-c" if normalized == "sh" else "-lc", command])

    def test_find_binary_macos_fallbacks_and_executable_check(self):
        for name, fallback in (("tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale"),
                               ("cloudflared", "/opt/homebrew/bin/cloudflared"),
                               ("another", "/usr/local/bin/another")):
            with self.subTest(name=name), mock.patch.object(shutil, "which", return_value=None), \
                 mock.patch.object(Path, "is_file", autospec=True, side_effect=lambda p: p.as_posix() == fallback), \
                 mock.patch.object(os, "access", return_value=True):
                self.assertEqual(pos.find_binary(name), fallback)
        with mock.patch.object(shutil, "which", return_value=None), mock.patch.object(Path, "is_file", return_value=True), mock.patch.object(os, "access", return_value=False):
            self.assertIsNone(pos.find_binary("missing"))
            self.assertIsNone(pos.find_binary("../unsafe"))

    def test_cpu_samples_mach_counters_not_proc(self):
        with mock.patch.object(pos, "_LAST_MACOS_CPU_TIMES", None), \
             mock.patch.object(pos, "_macos_cpu_ticks", side_effect=[(10, 10, 80, 0), (30, 20, 150, 0)]), \
             mock.patch.object(Path, "read_text", side_effect=AssertionError("macOS must not read /proc")):
            self.assertEqual(pos.cpu_percent(), 0)
            self.assertEqual(pos.cpu_percent(), 30)

    def test_cpu_counter_wrap_and_failures(self):
        with mock.patch.object(pos, "_LAST_MACOS_CPU_TIMES", (2**32 - 10, 0, 100, 0)), \
             mock.patch.object(pos, "_macos_cpu_ticks", return_value=(10, 0, 180, 0)):
            self.assertEqual(pos.cpu_percent(), 20)
        with mock.patch.object(pos, "_macos_cpu_ticks", side_effect=OSError("unavailable")):
            self.assertEqual(pos.cpu_percent(), 0)

    def test_memory_sysctl_vm_stat_uses_actual_page_size(self):
        vm = 'Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 32768.\nPages inactive: 16384.\nPages speculative: 16384.\nPages purgeable: 8192.\n'
        with mock.patch.object(subprocess, "run", side_effect=[result(str(2 * 1024**3)), result(vm)]) as run, \
             mock.patch.object(pos, "find_binary", side_effect=lambda n: "/usr/bin/" + n), \
             mock.patch.object(Path, "read_text", side_effect=AssertionError("macOS must not read /proc")):
            self.assertEqual(pos.memory_info(), {"ram_pct": 50, "ram_total_gb": 2, "ram_free_gb": 1})
            self.assertEqual(run.call_args_list[0].args[0][-2:], ["-n", "hw.memsize"])
            self.assertEqual(run.call_args_list[1].args[0], ["/usr/bin/vm_stat"])

    def test_memory_error_is_safe(self):
        with mock.patch.object(subprocess, "run", side_effect=OSError("missing")):
            self.assertEqual(pos.memory_info()["ram_total_gb"], 0)

    def test_disks_include_mounted_volumes_and_deduplicate_device(self):
        mounts = '/dev/disk1 on / (apfs, local)\n/dev/disk1 on /Volumes/Macintosh HD (apfs, local)\n/dev/disk2 on /Volumes/External Drive (apfs, local)\n'
        with mock.patch.object(subprocess, "run", return_value=result(mounts)), \
             mock.patch.object(pos, "find_binary", return_value="/sbin/mount"), \
             mock.patch.object(os.path, "exists", return_value=True), \
             mock.patch.object(os, "stat", side_effect=lambda p: SimpleNamespace(st_dev=2 if str(p) == "/Volumes/External Drive" else 1)), \
             mock.patch.object(shutil, "disk_usage", return_value=SimpleNamespace(total=10 * 1024**3, free=4 * 1024**3, used=6 * 1024**3)):
            disks = pos.disk_info()
            self.assertEqual(set(disks), {"/", "/Volumes/External Drive"})
            self.assertEqual(disks["/"]["used_pct"], 60)

    def test_disks_exclude_macos_internal_apfs_volumes(self):
        mounts = (
            '/dev/disk1 on / (apfs, local)\n'
            '/dev/disk1 on /System/Volumes/VM (apfs, local)\n'
            '/dev/disk1 on /System/Volumes/Preboot (apfs, local)\n'
            '/dev/disk1 on /System/Volumes/Update (apfs, local)\n'
            '/dev/disk3 on /System/Volumes/xarts (apfs, local)\n'
            '/dev/disk1 on /Volumes/Recovery (apfs, local)\n'
            '/dev/disk2 on /Volumes/External Drive (apfs, local)\n'
        )
        with mock.patch.object(subprocess, "run", return_value=result(mounts)), \
             mock.patch.object(pos, "find_binary", return_value="/sbin/mount"), \
             mock.patch.object(os.path, "exists", return_value=True), \
             mock.patch.object(os, "stat", side_effect=lambda p: SimpleNamespace(st_dev=2 if str(p) == "/Volumes/External Drive" else 1)), \
             mock.patch.object(shutil, "disk_usage", return_value=SimpleNamespace(total=10 * 1024**3, free=4 * 1024**3, used=6 * 1024**3)):
            disks = pos.disk_info()
        self.assertEqual(set(disks), {"/", "/Volumes/External Drive"})

    def test_internal_mount_predicate(self):
        for internal in ("/System/Volumes/VM", "/System/Volumes/Preboot", "/System/Volumes/Update",
                         "/System/Volumes/xarts", "/System/Volumes/iSCPreboot", "/System/Volumes/Hardware",
                         "/Volumes/Recovery", "/System/Volumes"):
            self.assertTrue(pos._is_macos_internal_mount(internal), internal)
        for user in ("/", "/Volumes/External Drive", "/Volumes/Macintosh HD"):
            self.assertFalse(pos._is_macos_internal_mount(user), user)

    def test_windows_json_preserves_quotes_and_unicode(self):
        window = {"id": "42:1", "title": 'a\t\n" \\ 中文', "left": -100, "top": 10, "width": 800, "height": 600, "_pid": 42, "_index": 1}
        with mock.patch.object(pos, "_run_macos_script", return_value=result(json.dumps([window]))) as run:
            self.assertEqual(pos.list_windows(), [window])
            self.assertTrue(run.call_args.kwargs["javascript"])
            self.assertIn("System Events", run.call_args.args[0])

    def test_window_actions_pass_untrusted_titles_as_data(self):
        title = '" & do shell script "injected" --\n中文'
        window = {"id": "42:1", "title": title, "left": 10, "top": 20, "width": 640, "height": 480, "_pid": 42, "_index": 1}
        with mock.patch.object(pos, "_find_window", return_value=window), \
             mock.patch.object(subprocess, "run", return_value=result()) as run:
            for action in (lambda: pos.focus_window(title), lambda: pos.close_window(title),
                           lambda: pos.resize_move_window(title, x=-5, width=900),
                           lambda: pos.set_window_state(title, "minimize"),
                           lambda: pos.set_window_state(title, "maximize"),
                           lambda: pos.set_window_state(title, "restore")):
                self.assertTrue(action()[0])
                argv = run.call_args.args[0]
                script = argv[argv.index("-e") + 1]
                self.assertNotIn(title, script)
                self.assertEqual(argv[argv.index("--") + 1:][:3], ["42", "1", title])
                self.assertIn('name of w is not expectedTitle', script)
            self.assertFalse(pos.set_window_state(title, "unknown")[0])

    def test_window_failures_and_active_title(self):
        with mock.patch.object(pos, "_run_macos_script", return_value=result('Window Title\n')):
            self.assertEqual(pos.active_window_title(), "Window Title")
        with mock.patch.object(pos, "_run_macos_script", return_value=result("", 1, "not authorized")):
            self.assertEqual(pos.list_windows(), [])
            self.assertEqual(pos.active_window_title(), "")
            self.assertFalse(pos._macos_window_action({"_pid": 1, "_index": 1, "title": "x"}, "focus")[0])
        with mock.patch.object(pos, "_find_window", return_value=None):
            self.assertFalse(pos.focus_window("missing")[0])

    def test_native_monitor_rectangles_not_xrandr(self):
        rects = [(-1920, 0, 0, 1080), (0, 0, 1512, 982)]
        with mock.patch.object(pos, "_macos_monitor_rects", return_value=rects), mock.patch.object(subprocess, "run", side_effect=AssertionError("No xrandr on macOS")):
            self.assertEqual(pos.list_monitors(), rects)

    def test_open_app_arguments_and_documents_without_shell(self):
        with mock.patch.object(pos, "find_binary", side_effect=lambda n: "/usr/bin/open" if n == "open" else None), \
             mock.patch.object(subprocess, "run", return_value=result()) as run:
            arguments = ['--flag', 'value with spaces', '"; echo injected']
            self.assertTrue(pos.open_application("/Applications/My App.app", arguments)[0])
            self.assertEqual(run.call_args.args[0], ["/usr/bin/open", "-a", "/Applications/My App.app", "--args", *arguments])
            self.assertTrue(pos.open_application("https://example.invalid/a?b=1")[0])
            self.assertEqual(run.call_args.args[0], ["/usr/bin/open", "--", "https://example.invalid/a?b=1"])
            self.assertFalse(run.call_args.kwargs.get("shell", False))

    def test_screenshot_region_all_screens_cleanup_and_tcc_error(self):
        from PIL import Image
        saved = []

        def capture(argv, **kwargs):
            saved.append(argv)
            Image.new("RGB", (30, 40), "white").save(argv[-1])
            return result()

        with mock.patch.object(pos, "find_binary", return_value="/usr/sbin/screencapture"), \
             mock.patch.object(subprocess, "run", side_effect=capture), \
             mock.patch.object(pos, "list_monitors", return_value=[(-100, 0, 0, 80), (0, 0, 120, 100)]):
            image = pos.take_screenshot_pil(bbox=(-10, 20, 20, 60))
            self.assertEqual(image.size, (30, 40))
            image.close()
            self.assertIn("-x", saved[-1])
            self.assertEqual(saved[-1][saved[-1].index("-R") + 1], "-10,20,30,40")
            self.assertFalse(Path(saved[-1][-1]).exists())
            pos.take_screenshot_pil(all_screens=True).close()
            self.assertEqual(saved[-1][saved[-1].index("-R") + 1], "-100,0,220,100")
            pos.take_screenshot_pil().close()
            self.assertIn("-m", saved[-1])
            with self.assertRaises(ValueError):
                pos.take_screenshot_pil(bbox=(0, 0, 0, 0))
        with mock.patch.object(pos, "find_binary", return_value="screencapture"), mock.patch.object(subprocess, "run", return_value=result("", 1, "denied")):
            with self.assertRaisesRegex(RuntimeError, "Screen Recording"):
                pos.take_screenshot_pil()

    def test_launchd_plist_escaping_and_runtime_sync(self):
        base = ROOT / 'directory with spaces & "quotes" $(touch nope)'
        python = base / ".venv/bin/python3"
        content = pos.build_macos_launchd_plist(base, python)
        data = plistlib.loads(content.encode())
        self.assertEqual(data["Label"], "com.gemini-pc-agent.watchdog")
        self.assertTrue(data["RunAtLoad"])
        self.assertEqual(data["LimitLoadToSessionType"], "Aqua")
        self.assertEqual(data["WorkingDirectory"], str(base.resolve()))
        argv = data["ProgramArguments"]
        self.assertEqual(argv[-2:], [str(python), str(base.resolve() / "watchdog.py")])
        self.assertIn("--sync-runtime", argv[2])
        self.assertIn("exec", argv[2])
        self.assertNotIn(str(base), argv[2])
        self.assertIn("/opt/homebrew/bin", data["EnvironmentVariables"]["PATH"])
        self.assertNotIn("GEMINI_AGENT_TOKEN", content)

    def test_launchd_toggle_never_stops_running_services(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(Path, "home", return_value=Path(td)), \
             mock.patch.object(subprocess, "run", side_effect=AssertionError("Must not call launchctl/systemctl")), \
             mock.patch.object(subprocess, "Popen", side_effect=AssertionError("Must not start another watchdog")):
            base = Path(td) / "project"
            base.mkdir()
            runtime = base / "logs/runtime.json"
            runtime.parent.mkdir()
            runtime.write_text('{"running": true}')
            self.assertFalse(pos.autostart_status(base)["enabled"])
            enabled = pos.set_autostart(base, True)
            self.assertTrue(enabled["ok"])
            self.assertTrue(enabled["enabled"])
            self.assertEqual(enabled["backend"], "launchd")
            self.assertIn("next login", enabled["note"])
            self.assertEqual(Path(enabled["path"]).name, "com.gemini-pc-agent.watchdog.plist")
            self.assertTrue(pos.set_autostart(base, True)["ok"])
            disabled = pos.set_autostart(base, False)
            self.assertTrue(disabled["ok"])
            self.assertFalse(disabled["enabled"])
            self.assertEqual(runtime.read_text(), '{"running": true}')
            self.assertTrue(pos.set_autostart(base, False)["ok"])

    def test_security_defaults_macos_and_absolute_keychains(self):
        denied = pos.default_path_denylist()
        for path in ("/System", "/Library/Keychains", "/private/etc/sudoers", str(Path.home() / "Library/Keychains")):
            self.assertIn(path, denied)
        patterns = [re.compile(p) for p in pos.default_command_denylist_regex()]
        for cmd in ("diskutil eraseDisk APFS disk disk3", "diskutil secureErase 0 disk2", "diskutil apfs deleteContainer disk3", "newfs_apfs /dev/disk3", "asr restore --source a --target b --erase", "rm -rf /", "format C:"):
            self.assertTrue(any(p.search(cmd) for p in patterns), cmd)
        for cmd in ("diskutil list", "diskutil info disk1", "echo hello"):
            self.assertFalse(any(p.search(cmd) for p in patterns), cmd)


class CapabilityMatrixTests(unittest.TestCase):
    def caps(self, family, session, binaries=(), modules=()):
        return capabilities.detect_platform_capabilities(is_windows=family == "windows", is_linux=family == "linux", is_macos=family == "macos",
            display_env={"session_type": session}, which_fn=lambda b: "/usr/bin/" + b if b in binaries else None,
            has_module_fn=lambda m: m in modules)

    def test_macos_matrix(self):
        caps = self.caps("macos", "headless", {"screencapture", "osascript", "pbcopy", "pbpaste"}, {"pyautogui", "PIL"})
        for field in ("has_display", "screenshot", "mouse_keyboard", "window_management", "clipboard", "notifications"):
            self.assertTrue(caps[field], field)
        self.assertEqual(caps["os_family"], "macos")
        self.assertEqual(caps["display_server"], "macos")
        self.assertEqual(caps["screenshot_backend"], "screencapture")
        self.assertEqual(caps["window_backend"], "osascript")
        self.assertEqual(caps["autostart_backend"], "launchd")
        self.assertFalse(caps["uia"])

    def test_macos_missing_modules_and_binaries(self):
        caps = self.caps("macos", "macos")
        for field in ("mouse_keyboard", "screenshot", "window_management", "clipboard", "notifications", "uia"):
            self.assertFalse(caps[field], field)
        caps = self.caps("macos", "macos", modules={"PIL"})
        self.assertEqual(caps["screenshot_backend"], "pillow")

    def test_windows_and_linux_matrix_unchanged(self):
        win = self.caps("windows", "windows")
        self.assertTrue(all(win[k] for k in ("uia", "clipboard", "screenshot", "mouse_keyboard", "window_management")))
        self.assertEqual(win["autostart_backend"], "windows_startup")
        x11 = self.caps("linux", "x11", {"wmctrl", "xclip", "scrot", "systemctl"}, {"pyautogui"})
        self.assertEqual(x11["window_backend"], "wmctrl")
        self.assertEqual(x11["screenshot_backend"], "scrot")
        self.assertEqual(x11["autostart_backend"], "systemd_user")
        wayland = self.caps("linux", "wayland", {"grim", "wl-copy", "wl-paste"})
        self.assertEqual(wayland["screenshot_backend"], "grim")
        self.assertEqual(wayland["clipboard_backend"], "wl-clipboard")
        headless = self.caps("linux", "headless")
        self.assertFalse(headless["has_display"])
        self.assertFalse(headless["screenshot"])
        self.assertEqual(headless["autostart_backend"], "xdg_autostart")


class ServerAndScriptIntegrationTests(unittest.TestCase):
    def test_server_macos_session_zsh_and_app_arguments(self):
        import server
        with mock.patch.multiple(pos, IS_WINDOWS=False, IS_LINUX=False, IS_MACOS=True), \
             mock.patch.object(pos, "open_application", return_value=(True, "Opened app")) as launch, \
             mock.patch.object(server, "_log"):
            server._require_session()
            self.assertEqual(server.open_application("App.app", '--flag "argument with spaces"'), "Opened app")
            launch.assert_called_once_with("App.app", ["--flag", "argument with spaces"])
            self.assertIn("zsh", server.run_command.__annotations__["shell"])

    @unittest.skipIf(sys.platform == "win32", "POSIX shell syntax test")
    @unittest.skipUnless(shutil.which("bash"), "bash is not installed")
    def test_shell_scripts_parse_on_host_bash(self):
        bash = "/bin/bash" if Path("/bin/bash").exists() else shutil.which("bash")
        for name in ("start.sh", "setup.sh", "install.sh", "install-autostart.sh", "new-token.sh"):
            with self.subTest(script=name):
                proc = subprocess.run([bash, "-n", str(ROOT / name)], capture_output=True, text=True, timeout=10)
                self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("mapfile -t", (ROOT / "start.sh").read_text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
