"""Mocked macOS operations regressions; no installers, real services or user config touched.

Run with: python -m unittest discover -s tests -p test_macos_operations.py -v
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import doctor
import platform_os as pos
import tailscale_manager as tsm

APP_CLI = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
MAC_CAPS = {
    "os_family": "macos", "os_label": "macOS", "display_server": "macos",
    "has_display": True, "screenshot": True, "screenshot_backend": "screencapture",
    "clipboard": True, "clipboard_backend": "pbcopy", "window_backend": "osascript",
    "mouse_keyboard": True, "browser": True,
}


class TailscaleLookupTests(unittest.TestCase):
    def test_path_takes_priority_over_app_bundle(self):
        with mock.patch.object(pos, "IS_MACOS", True), \
             mock.patch.object(pos, "find_binary", return_value="/mock/tailscale"), \
             mock.patch.object(Path, "is_file") as is_file:
            self.assertEqual(tsm._find_tailscale(), "/mock/tailscale")
            is_file.assert_not_called()

    def test_app_fallback_used_by_doctor_without_running_cli(self):
        with mock.patch.object(pos, "IS_MACOS", True), \
             mock.patch.object(pos, "find_binary", return_value=None), \
             mock.patch.object(Path, "is_file", return_value=True), \
             mock.patch.object(tsm.os, "access", return_value=True), \
             mock.patch.object(tsm, "get_live_status", return_value={"available": True}) as probe:
            self.assertEqual(doctor._default_ts_probe(8443, 8767, "private"), {"available": True})
            probe.assert_called_once_with(
                APP_CLI, desired_https_port=8443, target_port=8767, desired_expose="private",
            )

    def test_app_fallback_is_macos_only_and_requires_executable(self):
        for is_mac, is_file, executable in ((False, True, True), (True, False, True), (True, True, False)):
            with self.subTest(is_mac=is_mac, is_file=is_file, executable=executable), \
                 mock.patch.object(pos, "IS_MACOS", is_mac), \
                 mock.patch.object(pos, "find_binary", return_value=None), \
                 mock.patch.object(Path, "is_file", return_value=is_file), \
                 mock.patch.object(tsm.os, "access", return_value=executable):
                self.assertIsNone(tsm._find_tailscale())


class MacDoctorTests(unittest.TestCase):
    def gui_checks(self, missing=()):
        with mock.patch.object(pos, "find_binary", side_effect=lambda name: None if name in missing else f"/mock/{name}"), \
             mock.patch.object(tsm, "_find_tailscale", return_value=APP_CLI), \
             mock.patch.object(subprocess, "run", side_effect=AssertionError("GUI command must not run")):
            return {c["name"]: c for c in doctor._check_gui(caps_probe=lambda: MAC_CAPS)}

    def test_native_tools_and_explicit_unverified_tcc_hints(self):
        checks = self.gui_checks()
        self.assertEqual(checks["macos_tools"]["status"], "PASS")
        for tool in ("screencapture", "pbcopy", "osascript", "caffeinate", "tailscale", "cloudflared"):
            self.assertIn(tool, checks["macos_tools"]["detail"])
        hint = checks["macos_permissions"]
        self.assertEqual(hint["status"], "WARN")
        for text in ("Screen Recording", "Accessibility", "launchd", "not verified", "System Events"):
            self.assertIn(text, hint["detail"])
        self.assertNotIn("sudo apt", hint["detail"])

    def test_missing_native_tool_warns_but_tunnel_tools_are_optional(self):
        self.assertEqual(self.gui_checks(missing=("screencapture",))["macos_tools"]["status"], "WARN")
        optional = self.gui_checks(missing=("cloudflared",))
        self.assertEqual(optional["macos_tools"]["status"], "PASS")
        self.assertIn("not installed (optional)", optional["macos_tools"]["detail"])

    def test_full_macos_report_is_readonly_with_mocked_probes(self):
        with tempfile.TemporaryDirectory(prefix="gpa_mock_doctor_") as td, \
             mock.patch.multiple(pos, IS_MACOS=True, IS_LINUX=False, IS_WINDOWS=False), \
             mock.patch.object(pos, "find_binary", side_effect=lambda name: f"/mock/{name}"), \
             mock.patch.object(tsm, "_find_tailscale", return_value=APP_CLI), \
             mock.patch.object(doctor.cfg, "load", side_effect=AssertionError("must not load/migrate config")), \
             mock.patch.object(subprocess, "run", side_effect=AssertionError("must not run GUI/services")):
            base = Path(td)
            report = doctor.run_doctor(
                base, dep_checker=lambda: {name: "1.0" for name in ("mcp", "starlette", "uvicorn", "PyJWT")},
                pid_checker=lambda pid: False, tcp_probe=lambda host, port: False,
                http_probe=lambda url: {"ok": False, "status": None, "error": "mock offline"},
                ts_probe=lambda *args: {"available": False, "error": "mock offline"},
                perm_checker=lambda path: ("PASS", "mock permissions"), caps_probe=lambda: MAC_CAPS,
            )
            self.assertTrue(report["read_only"])
            self.assertEqual(report["platform"], "macos")
            self.assertIn("macos_permissions", [c["name"] for c in report["checks"]])
            self.assertEqual(list(base.iterdir()), [])

    def test_non_macos_gui_checks_unchanged(self):
        with mock.patch.object(pos, "find_binary", side_effect=AssertionError("not a Mac check")):
            checks = doctor._check_gui(caps_probe=lambda: {**MAC_CAPS, "os_family": "linux", "os_label": "Linux"})
        self.assertEqual([c["name"] for c in checks], ["display_session", "gui_backends"])


@unittest.skipUnless(shutil.which("node"), "Node.js is optional for mocked dashboard checks")
class DashboardOperationsTests(unittest.TestCase):
    def test_launchd_label_next_login_note_and_macos_paths_with_mock_dom(self):
        js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        helpers = js.split("  function formatAutostartBackend(backend) {", 1)[1].split("  // --- Render status & system ---", 1)[0]
        code = '''const assert = require("node:assert/strict");
const state = {};
const document = {};
const autoWrap = {};
const nodes = Object.fromEntries(["autostartToggle", "nodeIdentitySub", "nodeMetaBar", "macosPermissionHint", "tskCmd", "scopeProjects", "secAllowlist"].map(id => [id, {classList: {toggle: (_name, hidden) => { nodes[id].hidden = hidden; }}, closest: () => autoWrap}]));
const $ = id => nodes[id];
function formatAutostartBackend(backend) {''' + helpers + r'''
applyNodeUi({name: "MacOSPCAgent", platform: "macos", os_label: "macOS"}, {backend: "launchd"});
assert.equal(state.autostartBackendLabel, "launchd (macOS login)");
assert.match(autoWrap.title, /next login/);
assert.match(autoWrap.title, /not started, stopped or restarted/);
assert.equal(nodes.macosPermissionHint.hidden, false);
assert.match(nodes.scopeProjects.placeholder, /^\/Users\//);
assert.match(nodes.secAllowlist.placeholder, /^\/Users\//);
applyNodeUi({platform: "linux"}, {backend: "systemd_user"});
assert.equal(nodes.macosPermissionHint.hidden, true);
assert.match(nodes.scopeProjects.placeholder, /^\/home\//);
assert.equal(state.autostartBackendLabel, "systemd --user");
applyNodeUi({platform: "windows"}, {backend: "windows_startup"});
assert.equal(nodes.tskCmd.placeholder, "PowerShell command");
'''
        result = subprocess.run([shutil.which("node"), "-e", code], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipIf(os.name == "nt" or not shutil.which("bash"), "POSIX shell tests")
class ShellOperationsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="gpa_mock_macos_ops_")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name) / "agent with spaces"
        self.base.mkdir()
        self.bin = Path(self.temp.name) / "mock-bin"
        self.bin.mkdir()
        self.env = {**os.environ, "PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.base), "USER": "mock-user"}
        self.stub("uname", "printf 'Darwin\\n'\n")
        for cmd in ("launchctl", "systemctl", "loginctl", "pgrep", "kill"):
            self.stub(cmd, 'printf "%s\\n" "$0 $*" >> "$HOME/forbidden-calls"; exit 90\n')

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def script(self, name):
        path = self.base / name
        shutil.copyfile(ROOT / name, path)
        return path

    def run_script(self, name, *args):
        result = subprocess.run(
            [shutil.which("bash"), str(self.script(name)), *args], cwd=self.base,
            env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertFalse((self.base / "forbidden-calls").exists(), result.stdout + result.stderr)
        return result

    def test_start_status_defaults_on_bash32_without_config_or_network(self):
        # This interpreter stub prevents config imports and network health probes.
        self.stub("python3", "exit 1\n")
        result = self.run_script("start.sh", "--status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("NodeName: MacOSPCAgent", result.stdout)
        self.assertIn("Mode: tailscale (private)  Port: 8767  HTTPS_Port: 443", result.stdout)
        self.assertNotIn("mapfile:", result.stderr)
        self.assertFalse((self.base / "config.json").exists())
        self.assertFalse((self.base / "logs").exists())

    def test_clipboard_prefers_pbcopy_without_x11_display(self):
        self.env.pop("DISPLAY", None)
        self.env.pop("WAYLAND_DISPLAY", None)
        self.stub("pbcopy", '/bin/cat > "$HOME/mock-clipboard"\n')
        text = (ROOT / "start.sh").read_text(encoding="utf-8")
        clipboard_fn = text.split("copy_clipboard() {", 1)[1].split('\nif [[ "$ACTION" == "stop" ]]; then', 1)[0]
        result = subprocess.run(
            [shutil.which("bash"), "-c", 'set -euo pipefail\nOS_NAME=Darwin\ncopy_clipboard() {' + clipboard_fn + '\ncopy_clipboard "https://mock.invalid/token/mcp"'],
            env=self.env, cwd=self.base, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.base / "mock-clipboard").read_text(), "https://mock.invalid/token/mcp")

    def setup_python_mock(self, venv_ok=True):
        py = self.stub("python3", '''case "$*" in
  *'sys.version_info >= '*) printf '1\\n' ;;
  *'sys.version_info.major'*) printf '3.12.0\\n' ;;
  *'mcp'*) case "$*" in *'split'*) printf '1\\n';; *) printf '1.30.0\\n';; esac ;;
  *) exit 0 ;;
esac
''')
        if not venv_ok:
            py.write_text(py.read_text().replace('case "$*" in', 'if [[ "$*" == "-m venv --help" ]]; then exit 1; fi\ncase "$*" in', 1))
        venv = self.base / ".venv" / "bin"
        venv.mkdir(parents=True)
        shutil.copyfile(py, venv / "python")
        (venv / "python").chmod(0o755)
        for name in ("config.json", "secret-token.txt", "admin-token.txt", "start.sh", "new-token.sh"):
            (self.base / name).write_text("mock-data\n", encoding="utf-8")

    def test_setup_darwin_tools_and_permissions_without_installing(self):
        self.setup_python_mock()
        for cmd in ("screencapture", "pbcopy", "pbpaste", "osascript", "caffeinate", "tailscale", "cloudflared"):
            self.stub(cmd, "exit 90\n")  # Presence only: none may be executed.
        result = self.run_script("setup.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Setup (macOS)", result.stdout)
        for cmd in ("screencapture", "pbcopy", "osascript", "caffeinate", "tailscale", "cloudflared"):
            self.assertIn(cmd, result.stdout)
        self.assertIn("Screen Recording", result.stdout)
        self.assertIn("Accessibility", result.stdout)
        self.assertNotIn("sudo apt", result.stdout)
        self.assertNotIn("systemd", result.stdout)
        self.assertEqual((self.base / "config.json").read_text(), "mock-data\n")

    def test_macos_missing_venv_advice_not_apt(self):
        self.setup_python_mock(venv_ok=False)
        result = self.run_script("setup.sh")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("python.org or Homebrew", result.stderr)
        self.assertNotIn("sudo apt", result.stderr)

    def autostart_backend_mock(self):
        # The copied wrapper imports ONLY this mock backend from its sandbox cwd.
        self.stub("python3", 'exec "$MOCK_REAL_PYTHON" "$@"\n')
        self.env["MOCK_REAL_PYTHON"] = sys.executable
        self.env.pop("PYTHONPATH", None)
        (self.base / "platform_os.py").write_text('''import json
from pathlib import Path

def autostart_status(base):
    return {"enabled": False, "backend": "launchd", "path": str(base / "mock.plist")}

def set_autostart(base, enabled):
    (base / "backend-call.json").write_text(json.dumps({"base": str(base), "enabled": enabled}))
    return {**autostart_status(base), "ok": True, "enabled": enabled}
''', encoding="utf-8")

    def test_autostart_delegates_without_service_control_or_data_deletion(self):
        self.autostart_backend_mock()
        protected = ("config.json", "secret-token.txt", "logs/keep.log")
        for name in protected:
            path = self.base / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("keep-me\n", encoding="utf-8")
        for action in ("--enable", "--disable", "--status"):
            with self.subTest(action=action):
                result = self.run_script("install-autostart.sh", action)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('"backend": "launchd"', result.stdout)
                self.assertNotIn("systemd", result.stdout)
                self.assertNotIn("linger", result.stdout)
                if action != "--status":
                    call = json.loads((self.base / "backend-call.json").read_text())
                    self.assertEqual(call, {"base": str(self.base), "enabled": action == "--enable"})
                if action == "--enable":
                    self.assertIn("future logins", result.stdout)
                for name in protected:
                    self.assertEqual((self.base / name).read_text(), "keep-me\n")

    def test_macos_rejects_linger_before_any_mutation_and_help_is_platform_specific(self):
        self.autostart_backend_mock()
        result = self.run_script("install-autostart.sh", "--enable", "--linger")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.base / "backend-call.json").exists())
        help_result = self.run_script("install-autostart.sh", "--help")
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("future logins", help_result.stdout)
        for linux_text in ("systemd", "loginctl", "linger"):
            self.assertNotIn(linux_text, help_result.stdout)

    def test_installer_mac_banner_with_verified_release(self):
        from test_installer_integrity import _MockReleaseServer, _build_archives, _sha256_bytes

        server = _MockReleaseServer()
        try:
            _, archive = _build_archives("v1.7.0")
            name = "gemini-pc-agent-v1.7.0.tar.gz"
            for user_file in ("config.json", "secret-token.txt", "admin-token.txt"):
                (self.base / user_file).write_text("mock-data\n", encoding="utf-8")
            server.releases = [{"tag_name": "v1.7.0", "draft": False, "prerelease": False}]
            server.files = {
                "/dl/v1.7.0/SHA256SUMS.txt": f"{_sha256_bytes(archive)}  {name}\n".encode(),
                f"/dl/v1.7.0/{name}": archive,
            }
            result = subprocess.run(
                [shutil.which("bash"), str(ROOT / "install.sh"), "--dir", str(self.base),
                 "--api-base", f"http://127.0.0.1:{server.port}/api",
                 "--download-base", f"http://127.0.0.1:{server.port}/dl", "--tag", "v1.7.0"],
                cwd=self.base, env=self.env, capture_output=True, text=True, timeout=30,
            )
        finally:
            server.close()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Installer (macOS)", result.stdout)
        self.assertIn("FAKE_SETUP_SH", result.stdout)
        self.assertIn("SHA-256", result.stdout)
        self.assertEqual((self.base / "config.json").read_text(), "mock-data\n")
        self.assertEqual((self.base / "secret-token.txt").read_text(), "mock-data\n")
        self.assertNotIn("sudo apt", result.stdout)


if __name__ == "__main__":
    unittest.main()
