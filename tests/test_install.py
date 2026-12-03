"""Tests for service-manager integration (launchd / systemd units).

The installers are the part that broke in the field: a unit pinned to an
interpreter that later vanished kept the tray from ever starting again. These
tests write into a temporary HOME and stub the launchctl/systemctl boundary, so
nothing touches the real service.
"""

import os
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import load_vpn  # noqa: E402

vpn = load_vpn()
SCRIPT = Path("/x/vpn")
PYTHON = Path("/usr/bin/python3")
LOG = Path("/tmp/vpn.log")


def completed(returncode=0, stdout="", stderr=""):
    import subprocess
    return subprocess.CompletedProcess(args=[], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


class InstallTest(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.plist = self.home / "daemon.plist"
        self.tray_plist = self.home / "tray.plist"
        # PLIST_PATH/TRAY_PLIST_PATH only exist on the macOS branch of `vpn`'s
        # per-platform constants, so create them here: the launchd installers
        # are pure string work and are worth exercising on Linux CI too.
        for name, value in (("PLIST_PATH", self.plist),
                            ("TRAY_PLIST_PATH", self.tray_plist),
                            ("HOME", self.home)):
            patcher = mock.patch.object(vpn, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)


class MacOsInstallTests(InstallTest):
    def _launcher(self, returncode=0, stderr="", record=None):
        def fake(*args):
            if record is not None:
                record.append(args)
            if args and args[0] == "bootstrap":
                return completed(returncode, stderr=stderr)
            return completed(0)
        return mock.patch.object(vpn.MacOSOps, "_launchctl", side_effect=fake)

    def test_daemon_unit_is_written_and_loaded(self):
        calls = []
        with self._launcher(record=calls):
            code, message = vpn.MacOSOps().install_service(SCRIPT, PYTHON, LOG)
        self.assertEqual(code, 0)
        self.assertIn("installed launchd job", message)
        data = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(data["Label"], vpn.SERVICE_LABEL)
        self.assertEqual(data["ProgramArguments"], [str(PYTHON), str(SCRIPT), "daemon"])
        self.assertIs(data["KeepAlive"], True)
        self.assertEqual(data["StandardOutPath"], str(LOG))
        # bootout first (so a stale job cannot linger), then bootstrap, then kick
        self.assertEqual([call[0] for call in calls],
                         ["bootout", "bootstrap", "kickstart"])

    def test_daemon_install_surfaces_bootstrap_failure(self):
        with self._launcher(returncode=1, stderr="Bootstrap failed: 5"):
            code, message = vpn.MacOSOps().install_service(SCRIPT, PYTHON, LOG)
        self.assertEqual(code, 1)
        self.assertIn("Bootstrap failed: 5", message)

    def test_tray_unit_restarts_only_on_crash(self):
        with self._launcher():
            code, message = vpn.MacOSOps().install_tray(SCRIPT, PYTHON)
        self.assertEqual(code, 0)
        data = plistlib.loads(self.tray_plist.read_bytes())
        self.assertEqual(data["Label"], vpn.TRAY_LABEL)
        self.assertEqual(data["ProgramArguments"],
                         [str(PYTHON), str(SCRIPT.parent / "tray.py")])
        # A clean Quit must stay quit; only crashes get restarted.
        self.assertEqual(data["KeepAlive"], {"SuccessfulExit": False})

    def test_tray_install_surfaces_bootstrap_failure(self):
        with self._launcher(returncode=1, stderr="nope"):
            code, message = vpn.MacOSOps().install_tray(SCRIPT, PYTHON)
        self.assertEqual(code, 1)
        self.assertIn("nope", message)

    def test_uninstall_removes_both_units(self):
        self.plist.write_text("x")
        self.tray_plist.write_text("x")
        with self._launcher() as launcher:
            self.assertEqual(vpn.MacOSOps().uninstall_service(), 0)
            self.assertEqual(vpn.MacOSOps().uninstall_tray(), 0)
        self.assertFalse(self.plist.exists())
        self.assertFalse(self.tray_plist.exists())
        self.assertTrue(launcher.called)

    def test_uninstall_is_idempotent(self):
        with self._launcher():
            self.assertEqual(vpn.MacOSOps().uninstall_tray(), 0)
            self.assertEqual(vpn.MacOSOps().uninstall_tray(), 0)


class LinuxInstallTests(InstallTest):
    def _systemctl(self, returncode=0, stderr=""):
        def fake(*args):
            if "enable" in args:
                return completed(returncode, stderr=stderr)
            return completed(0)
        return mock.patch.object(vpn.LinuxOps, "_systemctl", side_effect=fake)

    def test_daemon_unit_is_written_and_enabled(self):
        ops = vpn.LinuxOps()
        with self._systemctl() as systemctl:
            code, message = ops.install_service(SCRIPT, PYTHON, LOG)
        self.assertEqual(code, 0)
        unit = ops._unit_path(vpn.SERVICE_LABEL).read_text()
        self.assertIn("Restart=on-failure", unit)
        self.assertIn("ExecStart={} {} daemon".format(PYTHON, SCRIPT), unit)
        self.assertIn("StandardError=append:{}".format(LOG), unit)
        verbs = [call[0][0] for call in systemctl.call_args_list]
        self.assertEqual(verbs, ["daemon-reload", "enable"])

    def test_tray_unit_and_autostart_entry(self):
        ops = vpn.LinuxOps()
        with self._systemctl():
            code, _ = ops.install_tray(SCRIPT, PYTHON)
        self.assertEqual(code, 0)
        desktop = self.home / ".config" / "autostart" / (vpn.TRAY_LABEL + ".desktop")
        self.assertTrue(desktop.exists())
        self.assertIn(str(SCRIPT.parent / "tray.py"), desktop.read_text())

    def test_enable_failure_is_reported(self):
        with self._systemctl(returncode=1, stderr="no session"):
            code, message = vpn.LinuxOps().install_service(SCRIPT, PYTHON, LOG)
        self.assertEqual(code, 1)
        self.assertIn("no session", message)

    def test_uninstall_removes_unit_and_autostart(self):
        ops = vpn.LinuxOps()
        with self._systemctl():
            ops.install_tray(SCRIPT, PYTHON)
            self.assertEqual(ops.uninstall_tray(), 0)
        self.assertFalse(ops._unit_path(vpn.TRAY_LABEL).exists())
        self.assertFalse((self.home / ".config" / "autostart" /
                          (vpn.TRAY_LABEL + ".desktop")).exists())


class OpsSelectionTests(unittest.TestCase):
    def test_platform_picks_the_right_ops(self):
        ops = vpn.get_ops()
        if sys.platform == "darwin":
            self.assertIsInstance(ops, vpn.MacOSOps)
        elif sys.platform.startswith("linux"):
            self.assertIsInstance(ops, vpn.LinuxOps)
        else:
            self.assertIs(type(ops), vpn.PlatformOps)

    def test_macos_helpers_use_the_platform_cli(self):
        ops = vpn.MacOSOps()
        with mock.patch.object(vpn.subprocess, "run",
                               return_value=completed(0, stdout="default via 1.1.1.1")):
            self.assertIn("1.1.1.1", ops.default_route())
            self.assertIn("1.1.1.1", ops.dns_servers())

    def test_macos_helpers_do_not_raise(self):
        boom = mock.Mock(side_effect=OSError("nope"))
        ops = vpn.MacOSOps()
        with mock.patch.object(vpn.subprocess, "run", boom):
            self.assertIn("failed", ops.default_route())
            self.assertIn("failed", ops.dns_servers())

    def test_airport_device_parsing(self):
        listing = "Hardware Port: Wi-Fi\nDevice: en0\n\nHardware Port: Ethernet\nDevice: en5\n"
        with mock.patch.object(vpn.subprocess, "run", return_value=completed(0, stdout=listing)):
            self.assertEqual(vpn._airport_device(), "en0")

    def test_airport_device_absent(self):
        with mock.patch.object(vpn.subprocess, "run", return_value=completed(0, stdout="")):
            self.assertIsNone(vpn._airport_device())


if __name__ == "__main__":
    unittest.main()
