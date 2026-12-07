"""Focused macOS tool regressions; no real GUI, power, clipboard, or notifications.

Run with the project's existing dependencies:
    python -m unittest tests.test_macos_tools -v
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import context_tools, power_sys, productivity


class _ToolCollector:
    """Expose registered functions without starting MCP or touching runtime state."""

    def __init__(self):
        self.tools = {}

    def tool(self, **_kwargs):
        def register(fn):
            self.tools[fn.__name__] = fn
            return fn
        return register


def _result(stdout="", stderr="", returncode=0):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


class _MacOSToolTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.multiple(power_sys.pos, IS_MACOS=True, IS_WINDOWS=False, IS_LINUX=False))
        self.stack.enter_context(mock.patch.object(power_sys, "_INHIBIT_PROC", None))
        self.stack.enter_context(mock.patch.object(power_sys, "_INHIBIT_DISPLAY_ON", None))
        self.audit = self.stack.enter_context(mock.patch.object(power_sys.security, "audit_log"))
        self.run = self.stack.enter_context(mock.patch.object(subprocess, "run", return_value=_result()))
        self.popen = self.stack.enter_context(mock.patch.object(subprocess, "Popen"))
        self.which = self.stack.enter_context(mock.patch.object(power_sys.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"))
        self.gui_env = self.stack.enter_context(mock.patch.object(power_sys.pos, "gui_env", return_value={}))
        self.display = self.stack.enter_context(mock.patch.object(power_sys.pos, "detect_display_env", return_value={"session_type": "macos", "display": "", "wayland_display": ""}))
        collector = _ToolCollector()
        power_sys.register(collector)
        productivity.register(collector)
        self.tools = collector.tools

    def child(self, *, running=True, pid=1234):
        proc = mock.Mock(pid=pid, returncode=None if running else 1)
        proc.poll.return_value = None if running else 1
        return proc


class MacOSSleepTests(_MacOSToolTest):
    def test_caffeinate_flags_and_parent_lifetime(self):
        for display, flag in ((False, "-i"), (True, "-di")):
            with self.subTest(display=display):
                power_sys._INHIBIT_PROC = None
                self.popen.return_value = self.child()
                self.assertTrue(self.tools["prevent_sleep"](keep_display_on=display).startswith("OK:"))
                args, kwargs = self.popen.call_args
                self.assertEqual(args[0], ["/usr/bin/caffeinate", flag, "-w", str(os.getpid())])
                self.assertTrue(kwargs["start_new_session"])
                self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
                self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
                self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
                self.assertNotIn("shell", kwargs)

    def test_repeated_enable_is_idempotent(self):
        self.popen.return_value = self.child()
        self.tools["prevent_sleep"]()
        self.assertIn("already ENABLED", self.tools["prevent_sleep"]())
        self.assertEqual(self.popen.call_count, 1)

    def test_setting_change_stops_and_reaps_old_child(self):
        old = self.child()
        power_sys._INHIBIT_PROC = old
        power_sys._INHIBIT_DISPLAY_ON = False
        self.popen.return_value = self.child(pid=1235)
        self.tools["prevent_sleep"](keep_display_on=True)
        old.terminate.assert_called_once_with()
        old.wait.assert_called_once_with(timeout=2)
        self.assertIs(power_sys._INHIBIT_PROC, self.popen.return_value)
        self.assertTrue(power_sys._INHIBIT_DISPLAY_ON)

    def test_disable_terminates_waits_and_clears_child(self):
        child = self.child()
        power_sys._INHIBIT_PROC = child
        self.assertIn("DISABLED", self.tools["prevent_sleep"](enabled=False))
        child.terminate.assert_called_once_with()
        child.wait.assert_called_once_with(timeout=2)
        self.assertIsNone(power_sys._INHIBIT_PROC)
        self.assertIsNone(power_sys._INHIBIT_DISPLAY_ON)
        self.popen.assert_not_called()

    def test_disable_kills_and_reaps_on_timeout(self):
        child = self.child()
        child.wait.side_effect = [subprocess.TimeoutExpired("caffeinate", 2), 0]
        power_sys._INHIBIT_PROC = child
        self.assertIn("DISABLED", self.tools["prevent_sleep"](enabled=False))
        child.kill.assert_called_once_with()
        self.assertEqual(child.wait.call_count, 2)
        self.assertIsNone(power_sys._INHIBIT_PROC)

    def test_failed_shutdown_retains_child_for_retry(self):
        child = self.child()
        child.wait.side_effect = subprocess.TimeoutExpired("caffeinate", 2)
        power_sys._INHIBIT_PROC = child
        self.assertTrue(self.tools["prevent_sleep"](enabled=False).startswith("ERROR:"))
        self.assertIs(power_sys._INHIBIT_PROC, child)

    def test_already_exited_child_is_reaped(self):
        child = self.child(running=False)
        power_sys._INHIBIT_PROC = child
        self.tools["prevent_sleep"](enabled=False)
        child.terminate.assert_not_called()
        child.wait.assert_called_once_with(timeout=2)
        self.assertIsNone(power_sys._INHIBIT_PROC)

    def test_exit_during_terminate_is_safe(self):
        child = self.child()
        child.terminate.side_effect = ProcessLookupError()
        power_sys._INHIBIT_PROC = child
        self.assertIn("DISABLED", self.tools["prevent_sleep"](enabled=False))
        child.wait.assert_called_once_with(timeout=2)

    def test_missing_binary_and_spawn_failure_are_errors(self):
        self.which.side_effect = None
        self.which.return_value = None
        self.assertIn("caffeinate not found", self.tools["prevent_sleep"]())
        self.popen.assert_not_called()
        self.which.return_value = "/usr/bin/caffeinate"
        self.popen.side_effect = OSError("could not spawn")
        self.assertIn("ERROR:", self.tools["prevent_sleep"]())
        self.assertIsNone(power_sys._INHIBIT_PROC)

    def test_early_child_failure_is_not_success(self):
        child = self.child(running=False)
        self.popen.return_value = child
        self.assertIn("ERROR:", self.tools["prevent_sleep"]())
        child.wait.assert_called_once_with(timeout=2)
        self.assertIsNone(power_sys._INHIBIT_PROC)

    def test_exit_cleanup_reaps_child(self):
        child = self.child()
        power_sys._INHIBIT_PROC = child
        power_sys._cleanup_macos_inhibitor()
        child.terminate.assert_called_once_with()
        child.wait.assert_called_once_with(timeout=2)
        self.assertIsNone(power_sys._INHIBIT_PROC)


class MacOSBatteryTests(_MacOSToolTest):
    def test_discharging_battery_and_remaining_time(self):
        self.run.return_value = _result("Now drawing from 'Battery Power'\n -InternalBattery-0 (id=123)\t73%; discharging; 2:31 remaining present: true\n")
        info = self.tools["get_battery_info"]()
        self.assertIn("power: Battery (unplugged)", info)
        self.assertIn("battery: 73%", info)
        self.assertIn("status: discharging", info)
        self.assertIn("remaining: 151 min", info)
        self.assertIn("device: InternalBattery-0", info)
        self.assertEqual(self.run.call_args.args[0], ["/usr/bin/pmset", "-g", "batt"])

    def test_ac_power_charging_and_charged(self):
        for pct, status, remaining in ((36, "charging", "1:04 remaining"), (100, "charged", "0:00 remaining")):
            with self.subTest(status=status):
                self.run.return_value = _result(f"Now drawing from 'AC Power'\n -InternalBattery-0 (id=123)\t{pct}%; {status}; {remaining} present: true\n")
                info = self.tools["get_battery_info"]()
                self.assertIn("power: AC Power (plugged in)", info)
                self.assertIn(f"battery: {pct}%", info)
                self.assertIn(f"status: {status}", info)
                self.assertIn("remaining: 64 min" if pct == 36 else "remaining: 0 min", info)

    def test_no_estimate_and_no_battery(self):
        self.run.return_value = _result("Now drawing from 'Battery Power'\n -InternalBattery-0 (id=123)\t0%; discharging; (no estimate) present: true\n")
        self.assertIn("remaining: n/a", self.tools["get_battery_info"]())
        self.run.return_value = _result("Now drawing from 'AC Power'\n")
        self.assertEqual(self.tools["get_battery_info"](), "power: AC Power (plugged in)\nbattery: none")

    def test_bad_output_command_failure_timeout_and_missing_binary(self):
        for result in (_result("not pmset output"), _result(stderr="denied", returncode=1)):
            self.run.return_value = result
            self.assertTrue(self.tools["get_battery_info"]().startswith("ERROR:"))
        self.run.side_effect = subprocess.TimeoutExpired("pmset", 5)
        self.assertTrue(self.tools["get_battery_info"]().startswith("ERROR:"))
        self.which.side_effect = None
        self.which.return_value = None
        self.assertIn("pmset not found", self.tools["get_battery_info"]())


class MacOSVolumeAndLockTests(_MacOSToolTest):
    def test_volume_fixed_script_and_safe_argv(self):
        for action in ("up", "down", "mute"):
            self.assertTrue(self.tools["set_volume"](action, steps=5).startswith("OK:"))
            argv = self.run.call_args.args[0]
            self.assertEqual(argv[:2], ["/usr/bin/osascript", "-e"])
            self.assertIn("on run argv", argv[2])
            self.assertEqual(argv[3:], ["--", action, "10"])
            self.assertNotIn("shell", self.run.call_args.kwargs)
        self.gui_env.assert_not_called()

    def test_volume_step_clamp_and_invalid_action(self):
        for steps, pct in ((-1, "2"), (99, "100")):
            self.tools["set_volume"]("up", steps=steps)
            self.assertEqual(self.run.call_args.args[0][-1], pct)
        self.run.reset_mock()
        self.assertTrue(self.tools["set_volume"]('up" & do shell script "bad').startswith("ERROR:"))
        self.run.assert_not_called()

    def test_volume_errors_do_not_fall_through_to_linux(self):
        self.run.return_value = _result(stderr="audio unavailable", returncode=1)
        self.assertIn("audio unavailable", self.tools["set_volume"]("up"))
        self.assertEqual(self.run.call_count, 1)
        self.run.side_effect = subprocess.TimeoutExpired("osascript", 5)
        self.assertIn("ERROR:", self.tools["set_volume"]("down"))
        self.which.side_effect = None
        self.which.return_value = None
        self.assertIn("osascript not found", self.tools["set_volume"]("mute"))

    def test_lock_screen_uses_real_session_lock(self):
        with mock.patch.object(power_sys.Path, "is_file", return_value=True):
            self.assertTrue(self.tools["lock_screen"]().startswith("OK:"))
        argv = self.run.call_args.args[0]
        self.assertEqual(Path(argv[0]).name, "CGSession")
        self.assertEqual(argv[1:], ["-suspend"])
        self.gui_env.assert_not_called()

    def test_lock_screen_fallback_is_lock_shortcut_not_display_sleep(self):
        with mock.patch.object(power_sys.Path, "is_file", return_value=False):
            self.assertTrue(self.tools["lock_screen"]().startswith("OK:"))
        argv = self.run.call_args.args[0]
        self.assertEqual(argv[0], "/usr/bin/osascript")
        self.assertIn('keystroke "q" using {control down, command down}', argv[2])
        self.assertNotIn("displaysleep", " ".join(argv))

    def test_lock_failure_tries_fallback_and_reports_permissions(self):
        self.run.side_effect = [_result(stderr="not supported", returncode=1), _result(stderr="not authorized", returncode=1)]
        with mock.patch.object(power_sys.Path, "is_file", return_value=True):
            result = self.tools["lock_screen"]()
        self.assertTrue(result.startswith("ERROR:"))
        self.assertIn("Accessibility permission", result)
        self.assertIn("not authorized", result)
        self.assertEqual(self.run.call_count, 2)

    def test_lock_missing_tools_is_clear_error(self):
        self.which.side_effect = None
        self.which.return_value = None
        with mock.patch.object(power_sys.Path, "is_file", return_value=False):
            self.assertTrue(self.tools["lock_screen"]().startswith("ERROR:"))
        self.run.assert_not_called()


class MacOSNotificationTests(_MacOSToolTest):
    def test_notification_text_is_data_not_applescript(self):
        title = '-e "title" \\ quote\n通知'
        message = 'hello" & do shell script "bad"\nsecond line'
        ok, _ = productivity.send_macos_notification(title, message)
        self.assertTrue(ok)
        argv = self.run.call_args.args[0]
        self.assertEqual(argv[:2], ["/usr/bin/osascript", "-e"])
        self.assertIn("on run argv", argv[2])
        self.assertNotIn(message, argv[2])
        self.assertEqual(argv[3:], ["--", title, message])
        self.assertNotIn("shell", self.run.call_args.kwargs)

    def test_notification_limits_and_errors(self):
        productivity.send_macos_notification("x" * 200, "y" * 600)
        self.assertEqual(self.run.call_args.args[0][-2:], ["x" * 120, "y" * 400])
        self.run.return_value = _result(stderr="not allowed", returncode=1)
        self.assertEqual(productivity.send_macos_notification("t", "m"), (False, "not allowed"))
        self.run.side_effect = subprocess.TimeoutExpired("osascript", 10)
        self.assertFalse(productivity.send_macos_notification("t", "m")[0])
        self.which.side_effect = None
        self.which.return_value = None
        self.assertIn("osascript", productivity.send_macos_notification("t", "m")[1])

    def test_auto_desktop_macos_and_legacy_config_route_to_macos(self):
        with mock.patch.object(productivity.cfg, "get", return_value="windows"), \
             mock.patch.object(productivity, "send_macos_notification", return_value=(True, "macOS sent")) as macos, \
             mock.patch.object(productivity, "send_linux_notification") as linux, \
             mock.patch.object(productivity, "send_windows_toast") as windows:
            for channel in ("auto", "desktop", "macos"):
                self.assertEqual(self.tools["notify_user"]("t", "m", channel), "OK: macOS sent")
            self.assertEqual(macos.call_count, 3)
            linux.assert_not_called()
            windows.assert_not_called()

    def test_configured_auto_and_none_use_native_desktop(self):
        for provider in ("auto", "none", "macos", "desktop"):
            with mock.patch.object(productivity.cfg, "get", return_value=provider), \
                 mock.patch.object(productivity, "send_macos_notification", return_value=(True, "macOS sent")) as native:
                self.assertTrue(productivity.send_notification("t", "m")[0])
                native.assert_called_once_with("t", "m")

    def test_native_windows_and_linux_routing_is_preserved(self):
        for windows_host, native in ((True, "send_windows_toast"), (False, "send_linux_notification")):
            with mock.patch.multiple(power_sys.pos, IS_MACOS=False, IS_WINDOWS=windows_host, IS_LINUX=not windows_host), \
                 mock.patch.object(productivity, native, return_value=(True, "sent")) as send:
                self.assertEqual(productivity.send_notification("t", "m", "desktop"), (True, "sent"))
                send.assert_called_once_with("t", "m")


class MacOSClipboardAndContextTests(_MacOSToolTest):
    def test_clipboard_returns_png_bytes_closes_image_and_creates_no_files(self):
        from PIL import Image as PILImage, ImageGrab

        source = PILImage.new("RGB", (3, 2), "red")
        original_close = source.close
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(productivity, "SHOTS_DIR", Path(td) / "shots"), \
             mock.patch.object(ImageGrab, "grabclipboard", return_value=source), \
             mock.patch.object(source, "close", wraps=original_close) as close:
            result = self.tools["clipboard_image"]()
            self.assertIsInstance(result.data, bytes)
            with PILImage.open(io.BytesIO(result.data)) as png:
                self.assertEqual(png.format, "PNG")
                self.assertEqual(png.size, (3, 2))
            close.assert_called_once_with()
            self.assertFalse((Path(td) / "shots").exists())
        self.display.assert_not_called()
        self.gui_env.assert_not_called()
        self.run.assert_not_called()
        self.which.assert_not_called()

    def test_clipboard_rejects_empty_and_file_lists_without_linux_fallback(self):
        from PIL import ImageGrab

        for clipboard in (None, ["/tmp/file.png"]):
            with mock.patch.object(ImageGrab, "grabclipboard", return_value=clipboard):
                with self.assertRaisesRegex(RuntimeError, "macOS clipboard"):
                    self.tools["clipboard_image"]()
        self.display.assert_not_called()
        self.run.assert_not_called()

    def test_clipboard_save_failure_still_closes_image(self):
        from PIL import ImageGrab

        source = mock.Mock()
        source.save.side_effect = OSError("encoding failed")
        with mock.patch.object(ImageGrab, "grabclipboard", return_value=source):
            with self.assertRaisesRegex(OSError, "encoding failed"):
                self.tools["clipboard_image"]()
        source.close.assert_called_once_with()
        self.run.assert_not_called()

    def test_runtime_reports_macos_actual_shell_and_native_display(self):
        with mock.patch.object(context_tools.platform, "system", return_value=""), \
             mock.patch.object(context_tools.cfg, "load", return_value={}), \
             mock.patch.object(context_tools.cfg, "get_node_name", return_value="test-node"), \
             mock.patch.object(context_tools.security, "get_access_scope", return_value={"mode": "project"}), \
             mock.patch.object(context_tools.capabilities, "get_platform_capabilities", return_value={}), \
             mock.patch.object(context_tools.pos, "default_shell", return_value="zsh"):
            env = context_tools._detect_runtime_environment()
        self.assertEqual(env["os_family"], "macos")
        self.assertEqual(env["os_name"], "macOS")
        self.assertTrue(env["default_shell"].startswith("zsh"))
        self.assertEqual(env["display_session"]["session_type"], "macos")
        self.assertFalse(any("headless" in note for note in env["platform_notes"]))
        self.assertTrue(any("Windows + Linux + macOS" in note for note in env["platform_notes"]))


class ExistingPlatformBehaviorTests(_MacOSToolTest):
    def test_windows_power_volume_and_lock_paths_are_unchanged(self):
        fake_windows = SimpleNamespace(kernel32=mock.Mock(), user32=mock.Mock())
        fake_windows.kernel32.SetThreadExecutionState.return_value = 1
        fake_windows.user32.LockWorkStation.return_value = 1
        with mock.patch.multiple(power_sys.pos, IS_MACOS=False, IS_WINDOWS=True), \
             mock.patch.object(power_sys.ctypes, "windll", fake_windows, create=True):
            self.assertTrue(self.tools["prevent_sleep"](keep_display_on=True).startswith("OK:"))
            fake_windows.kernel32.SetThreadExecutionState.assert_called_once_with(
                power_sys.ES_CONTINUOUS | power_sys.ES_SYSTEM_REQUIRED | power_sys.ES_DISPLAY_REQUIRED
            )
            self.assertTrue(self.tools["set_volume"]("mute").startswith("OK:"))
            self.assertEqual(fake_windows.user32.keybd_event.call_count, 2)
            self.assertEqual(self.tools["lock_screen"](), "OK: screen locked")
        self.run.assert_not_called()
        self.popen.assert_not_called()

    def test_linux_power_volume_and_lock_commands_are_preserved(self):
        with mock.patch.multiple(power_sys.pos, IS_MACOS=False, IS_WINDOWS=False, IS_LINUX=True):
            self.popen.return_value = self.child()
            self.assertIn("systemd-inhibit", self.tools["prevent_sleep"]())
            self.assertEqual(self.popen.call_args.args[0][:2], ["/usr/bin/systemd-inhibit", "--what=sleep"])
            self.assertIn("wpctl", self.tools["set_volume"]("up"))
            self.assertEqual(self.run.call_args.args[0], ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "10%+"])
            self.assertIn("loginctl", self.tools["lock_screen"]())
            self.assertEqual(self.run.call_args.args[0], ["loginctl", "lock-session"])


if __name__ == "__main__":
    unittest.main()
