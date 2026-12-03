"""Tests for the ``vpn`` CLI and watchdog.

Nothing here touches the real service, config, state file or pritunl-client:
every command goes through a patched subprocess boundary, and state/log paths
are redirected to a temporary directory.
"""

import contextlib
import io
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import load_vpn, write_script  # noqa: E402

vpn = load_vpn()

CFG = {"pritunl_client": "/fake/pritunl-client", "totp_secret": "GEZDGNBVGY3TQOJQ",
       "pin": "", "auto_wifi_reset": False}

# Shape of `pritunl-client list`. TYPE deliberately sits before STATE: reading
# STATE by column index is what caused the "no internet after wake" bug.
SAMPLE_LIST = """\
| ID | Name         | Type | State   | Server Address | Client Address |
| p1 | LinxoConnect | ovpn | Active  | 54.77.128.76   | 10.2.0.109/16  |
| p2 | Backup       | ovpn | Inactive| 1.2.3.4        | -              |
"""


def completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


class TempPathsMixin:
    """Point every file the module writes at a throwaway directory, and
    swallow the one-line status output the commands print."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        redirect = contextlib.redirect_stdout(io.StringIO())
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        base = Path(self._tmp.name)
        self.config_dir = base
        self.state_path = base / "state.json"
        self.log_path = base / "log.txt"
        for name, value in (("CONFIG_DIR", base), ("STATE_PATH", self.state_path),
                            ("LOG_PATH", self.log_path),
                            ("CONFIG_PATH", base / "config.json")):
            patcher = mock.patch.object(vpn, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def log_text(self):
        if not self.log_path.exists():
            return ""
        return self.log_path.read_text()


class ParseListTests(unittest.TestCase):
    def test_maps_columns_by_header_name(self):
        rows = vpn.parse_list(SAMPLE_LIST)
        self.assertEqual([r["id"] for r in rows], ["p1", "p2"])
        self.assertEqual(rows[0]["name"], "LinxoConnect")
        self.assertEqual(rows[0]["state"], "Active")
        self.assertEqual(rows[0]["server_addr"], "54.77.128.76")
        self.assertEqual(rows[0]["client_addr"], "10.2.0.109/16")

    def test_survives_reordered_and_extra_columns(self):
        text = ("| State | ID | Name | Server Address | Client Address | Notes |\n"
                "| Active | p1 | X | 1.1.1.1 | 10.0.0.2 | whatever |\n")
        row = vpn.parse_list(text)[0]
        self.assertEqual(row["state"], "Active")
        self.assertEqual(row["server_addr"], "1.1.1.1")
        self.assertEqual(row["client_addr"], "10.0.0.2")

    def test_skips_blank_ids_short_rows_and_prose(self):
        text = ("Profile list\n"
                "| ID | Name | State |\n"
                "|  | X | Active |\n"
                "| p1 | X |\n"
                "| p2 | Y | Inactive |\n")
        self.assertEqual([r["id"] for r in vpn.parse_list(text)], ["p2"])

    def test_no_header_means_no_rows(self):
        self.assertEqual(vpn.parse_list("| p1 | X | Active |\n"), [])


class TotpTests(unittest.TestCase):
    """RFC 6238 appendix B test vectors (SHA-1, 6-digit truncation)."""

    SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # base32 of "12345678901234567890"
    VECTORS = [(59, "94287082"), (1111111109, "07081804"), (1111111111, "14050471"),
               (1234567890, "89005924"), (2000000000, "69279037"),
               (20000000000, "65353130")]

    def test_rfc_vectors(self):
        for stamp, expected in self.VECTORS:
            with mock.patch.object(vpn.time, "time", return_value=stamp):
                code, _ = vpn.totp_now(self.SECRET)
            self.assertEqual(code, expected[-6:], "at {}".format(stamp))

    def test_seconds_remaining(self):
        with mock.patch.object(vpn.time, "time", return_value=59):
            self.assertEqual(vpn.totp_now(self.SECRET)[1], 1)
        with mock.patch.object(vpn.time, "time", return_value=60):
            self.assertEqual(vpn.totp_now(self.SECRET)[1], 30)

    def test_accepts_spaces_and_lowercase(self):
        with mock.patch.object(vpn.time, "time", return_value=59):
            code, _ = vpn.totp_now("gezd gnbv gy3t qojq gezd gnbv gy3t qojq")
        self.assertEqual(code, "287082")


class StateTests(TempPathsMixin, unittest.TestCase):
    def test_defaults_when_missing(self):
        self.assertEqual(vpn.load_state(), {"enabled": True, "user_action": "auto"})
        self.assertTrue(vpn.is_enabled())

    def test_round_trip_is_private_and_atomic(self):
        vpn.save_state({"enabled": False, "user_action": "manual_off"})
        self.assertEqual(vpn.load_state(),
                         {"enabled": False, "user_action": "manual_off"})
        self.assertFalse(vpn.is_enabled())
        mode = self.state_path.stat().st_mode & 0o777
        self.assertEqual(oct(mode), "0o600")
        self.assertEqual([p for p in self.config_dir.iterdir()
                          if p.name.startswith("state-")], [])

    def test_corrupt_or_wrong_type_falls_back_to_defaults(self):
        self.state_path.write_text("{not json")
        self.assertEqual(vpn.load_state()["enabled"], True)
        self.state_path.write_text("[1, 2]")
        self.assertEqual(vpn.load_state()["user_action"], "auto")


class InvariantTests(TempPathsMixin, unittest.TestCase):
    def test_defer_states_are_exactly_the_documented_set(self):
        self.assertEqual(set(vpn.DEFER_STATES),
                         {"active", "connecting", "system", "reconnecting",
                          "exiting", "disconnecting"})
        self.assertIn("system", vpn.DEFER_STATES)  # machine asleep: leave it alone

    def test_disconnect_records_intent_before_stopping(self):
        seen = {}

        def fake_stop(cfg):
            seen.update(vpn.load_state())
            return 0

        with mock.patch.object(vpn, "_stop_profile", side_effect=fake_stop):
            self.assertEqual(vpn.cmd_disconnect(CFG), 0)
        self.assertEqual(seen["user_action"], "manual_off")

    def test_disable_turns_off_auto_and_stops(self):
        vpn.save_state({"enabled": True, "user_action": "auto"})
        seen = {}

        def fake_stop(cfg):
            seen.update(vpn.load_state())
            return 0

        with mock.patch.object(vpn, "_stop_profile", side_effect=fake_stop):
            vpn.cmd_disable(CFG)
        self.assertFalse(seen["enabled"])
        self.assertEqual(seen["user_action"], "manual_off")

    def test_connect_clears_manual_off(self):
        vpn.save_state({"enabled": True, "user_action": "manual_off"})
        with mock.patch.object(vpn, "connect_profile", return_value=(0, "connected")):
            vpn.cmd_connect(CFG)
        self.assertEqual(vpn.load_state()["user_action"], "auto")

    def test_enable_turns_auto_back_on(self):
        vpn.save_state({"enabled": False, "user_action": "manual_off"})
        with mock.patch.object(vpn, "connect_profile", return_value=(0, "connected")):
            vpn.cmd_enable(CFG)
        state = vpn.load_state()
        self.assertTrue(state["enabled"])
        self.assertEqual(state["user_action"], "auto")


class EnsureTests(TempPathsMixin, unittest.TestCase):
    """`vpn ensure` must defer instead of spamming dial attempts."""

    class Ops:
        def __init__(self, reachable=True):
            self.reachable = reachable
            self.name = "test"

        def internet_ok(self):
            return self.reachable

    def _run(self, state="Inactive", enabled=True, reachable=True,
             profile=None):
        row = profile if profile is not None else {"id": "p1", "state": state,
                                                  "client_addr": "-", "server_addr": "-"}
        with mock.patch.object(vpn, "is_enabled", return_value=enabled), \
                mock.patch.object(vpn, "resolve_profile_id", return_value="p1"), \
                mock.patch.object(vpn, "get_profile", return_value=row), \
                mock.patch.object(vpn, "get_ops", return_value=self.Ops(reachable)), \
                mock.patch.object(vpn, "connect_profile",
                                  return_value=(0, "connected")) as connect:
            code = vpn.cmd_ensure(dict(CFG))
        return code, connect

    def test_disabled_does_nothing(self):
        code, connect = self._run(enabled=False)
        self.assertEqual(code, 0)
        connect.assert_not_called()

    def test_defers_on_every_defer_state(self):
        for state in vpn.DEFER_STATES:
            code, connect = self._run(state=state)
            self.assertEqual(code, 0, state)
            connect.assert_not_called()

    def test_defers_when_no_internet(self):
        code, connect = self._run(reachable=False)
        self.assertEqual(code, 1)
        connect.assert_not_called()
        self.assertIn("no internet", self.log_text())

    def test_connects_when_down_and_reachable(self):
        code, connect = self._run(state="Inactive")
        self.assertEqual(code, 0)
        connect.assert_called_once()
        self.assertIn("-> connecting p1", self.log_text())

    def test_missing_profile_is_an_error_not_a_crash(self):
        with mock.patch.object(vpn, "is_enabled", return_value=True), \
                mock.patch.object(vpn, "resolve_profile_id", return_value="p1"), \
                mock.patch.object(vpn, "get_profile", return_value=None), \
                mock.patch.object(vpn, "get_ops", return_value=self.Ops()):
            self.assertEqual(vpn.cmd_ensure(dict(CFG)), 1)


class ConnectTests(unittest.TestCase):
    def test_already_connected_is_a_noop(self):
        row = {"id": "p1", "state": "Active", "client_addr": "10.0.0.2",
               "server_addr": "1.1.1.1"}
        with mock.patch.object(vpn, "resolve_profile_id", return_value="p1"), \
                mock.patch.object(vpn, "get_profile", return_value=row), \
                mock.patch.object(vpn, "start_and_poll") as start:
            code, message = vpn.connect_profile(dict(CFG))
        self.assertEqual(code, 0)
        self.assertIn("already connected", message)
        start.assert_not_called()

    def test_start_failure_surfaces_the_client_message(self):
        with mock.patch.object(vpn, "run_client",
                               return_value=completed(1, stderr="boom\nsecond line\n")):
            row, error = vpn.start_and_poll("/fake/pritunl-client", "p1", "GEZDGNBV", "")
        self.assertIsNone(row)
        self.assertEqual(error, "start failed: second line")

    def test_rejected_totp_reports_rejected(self):
        row = {"id": "p1", "state": "Inactive"}
        with mock.patch.object(vpn, "run_client", return_value=completed(0)), \
                mock.patch.object(vpn, "get_profile", return_value=row), \
                mock.patch.object(vpn.time, "sleep", lambda *_: None):
            got, error = vpn.start_and_poll("/fake/pritunl-client", "p1", "GEZDGNBV", "")
        self.assertIsNone(got)
        self.assertEqual(error, "rejected")

    def test_active_profile_is_returned(self):
        row = {"id": "p1", "state": "Active", "client_addr": "10.0.0.2",
               "server_addr": "1.1.1.1"}
        with mock.patch.object(vpn, "run_client", return_value=completed(0)), \
                mock.patch.object(vpn, "get_profile", return_value=row), \
                mock.patch.object(vpn.time, "sleep", lambda *_: None):
            got, error = vpn.start_and_poll("/fake/pritunl-client", "p1", "GEZDGNBV", "")
        self.assertEqual(error, "")
        self.assertEqual(got["client_addr"], "10.0.0.2")


class TemplateTests(unittest.TestCase):
    def _render(self, keepalive, command="", script="/x/vpn", label="lbl"):
        return vpn.MAC_PLIST_TEMPLATE.format(
            label=label, script=script, python="/usr/bin/python3",
            log="/tmp/x.log", command=command, keepalive=keepalive)

    def test_daemon_plist_is_valid_and_always_kept_alive(self):
        data = plistlib.loads(self._render(
            vpn.KEEPALIVE_ALWAYS, command="\n        <string>daemon</string>",
            label=vpn.SERVICE_LABEL).encode())
        self.assertIs(data["KeepAlive"], True)
        self.assertIs(data["RunAtLoad"], True)
        self.assertEqual(data["ProgramArguments"][-1], "daemon")
        self.assertEqual(data["Label"], vpn.SERVICE_LABEL)

    def test_tray_plist_restarts_only_on_failure(self):
        data = plistlib.loads(self._render(
            vpn.KEEPALIVE_ON_FAILURE, script="/x/tray.py").encode())
        self.assertEqual(data["KeepAlive"], {"SuccessfulExit": False})
        self.assertEqual(data["ProgramArguments"], ["/usr/bin/python3", "/x/tray.py"])

    def test_systemd_unit_restarts_on_failure(self):
        unit = vpn.SYSTEMD_UNIT_TEMPLATE.format(
            description="d", exec_start="/usr/bin/python3 /x/vpn daemon", log="/tmp/x.log")
        self.assertIn("Restart=on-failure", unit)
        self.assertIn("ExecStart=/usr/bin/python3 /x/vpn daemon", unit)

    def test_quote_only_quotes_when_needed(self):
        self.assertEqual(vpn._quote("/usr/bin/python3"), "/usr/bin/python3")
        self.assertEqual(vpn._quote("/Users/a b/vpn"), '\"/Users/a b/vpn\"')
        self.assertEqual(vpn._quote('say "hi"'), '"say \\"hi\\""')


class TrayInterpreterTests(unittest.TestCase):
    """`vpn install --tray` must not pin an interpreter that cannot start."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_probe_accepts_and_rejects(self):
        good = write_script(self.base / "good", 0)
        bad = write_script(self.base / "bad", 1)
        self.assertTrue(vpn._can_run_tray(good))
        self.assertFalse(vpn._can_run_tray(bad))
        self.assertFalse(vpn._can_run_tray(self.base / "missing"))

    def test_select_skips_a_python_without_the_dependencies(self):
        bad = write_script(self.base / "bad", 1)
        good = write_script(self.base / "good", 0)
        with mock.patch.object(vpn.sys, "executable", str(bad)), \
                mock.patch.object(vpn.shutil, "which", return_value=str(good)):
            chosen, error = vpn.select_tray_python()
        self.assertEqual(chosen, good)
        self.assertEqual(error, "")

    def test_select_reports_a_clear_failure(self):
        bad = write_script(self.base / "bad", 1)
        with mock.patch.object(vpn.sys, "executable", str(bad)), \
                mock.patch.object(vpn.shutil, "which", return_value=None):
            chosen, error = vpn.select_tray_python()
        self.assertIsNone(chosen)
        self.assertIn("cannot import", error)
        self.assertIn("requirements.txt", error)

    def test_select_reports_when_no_interpreter_exists(self):
        missing = self.base / "nope"
        with mock.patch.object(vpn.sys, "executable", str(missing)), \
                mock.patch.object(vpn.shutil, "which", return_value=None):
            chosen, error = vpn.select_tray_python()
        self.assertIsNone(chosen)
        self.assertIn("no python3", error)


class ConfigTests(TempPathsMixin, unittest.TestCase):
    def _write(self, payload):
        vpn.CONFIG_PATH.write_text(payload)

    def test_missing_config_names_the_path(self):
        with self.assertRaises(vpn.VPNError) as caught:
            vpn.load_config()
        self.assertIn("Config not found", str(caught.exception))

    def test_invalid_json_is_reported(self):
        self._write("{ nope")
        with self.assertRaises(vpn.VPNError) as caught:
            vpn.load_config()
        self.assertIn("Invalid JSON", str(caught.exception))

    def test_secret_is_required(self):
        self._write('{"pin": "1234"}')
        with self.assertRaises(vpn.VPNError) as caught:
            vpn.load_config()
        self.assertIn("totp_secret", str(caught.exception))

    def test_defaults_are_filled_in(self):
        self._write('{"totp_secret": "GEZDGNBV"}')
        config = vpn.load_config()
        self.assertEqual(config["pin"], "")
        self.assertFalse(config["auto_wifi_reset"])
        self.assertTrue(config["pritunl_client"])


class ProfileTests(unittest.TestCase):
    def test_configured_profile_wins(self):
        with mock.patch.object(vpn, "get_rows") as rows:
            self.assertEqual(vpn.resolve_profile_id({"profile_id": "p9"}), "p9")
        rows.assert_not_called()

    def test_single_profile_is_detected(self):
        with mock.patch.object(vpn, "get_rows", return_value=[{"id": "p1"}]):
            self.assertEqual(vpn.resolve_profile_id(dict(CFG)), "p1")

    def test_no_profile_is_an_error(self):
        with mock.patch.object(vpn, "get_rows", return_value=[]):
            with self.assertRaises(vpn.VPNError) as caught:
                vpn.resolve_profile_id(dict(CFG))
        self.assertIn("No pritunl-client profiles", str(caught.exception))

    def test_several_profiles_must_be_disambiguated(self):
        with mock.patch.object(vpn, "get_rows", return_value=[{"id": "p1"}, {"id": "p2"}]):
            with self.assertRaises(vpn.VPNError) as caught:
                vpn.resolve_profile_id(dict(CFG))
        self.assertIn("p1, p2", str(caught.exception))

    def test_client_failure_is_wrapped(self):
        with mock.patch.object(vpn, "run_client", return_value=completed(1, stderr="sock gone")):
            with self.assertRaises(vpn.VPNError) as caught:
                vpn.get_rows("/fake/pritunl-client")
        self.assertIn("list failed: sock gone", str(caught.exception))


class StatusCommandTests(TempPathsMixin, unittest.TestCase):
    """`vpn status` is the tray's parse contract: keep the four lines."""

    def _run(self, state="Active", enabled=True, row=True):
        profile = None
        if row:
            profile = {"id": "p1", "name": "LinxoConnect", "state": state,
                       "client_addr": "10.2.0.109/16", "server_addr": "54.77.128.76"}
        with mock.patch.object(vpn, "resolve_profile_id", return_value="p1"), \
                mock.patch.object(vpn, "get_profile", return_value=profile), \
                mock.patch.object(vpn, "is_enabled", return_value=enabled):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = vpn.cmd_status(dict(CFG))
        return code, out.getvalue()

    def test_active_exits_zero_and_prints_the_contract(self):
        code, out = self._run()
        self.assertEqual(code, 0)
        lines = out.splitlines()
        for prefix in ("Profile:", "State:", "Client:", "Server:", "Auto-reconnect:"):
            self.assertTrue(any(line.startswith(prefix) for line in lines), prefix)
        self.assertIn("State:   Active", out)

    def test_down_exits_one(self):
        code, out = self._run(state="Inactive")
        self.assertEqual(code, 1)
        self.assertIn("Auto-reconnect: on", out)

    def test_disabled_is_reported_without_changing_the_exit_code(self):
        # Exit status tracks the tunnel, not the auto-reconnect switch.
        code, out = self._run(enabled=False)
        self.assertEqual(code, 0)
        self.assertIn("Auto-reconnect: off", out)
        code, out = self._run(state="Inactive", enabled=False)
        self.assertEqual(code, 1)

    def test_missing_profile_still_prints_a_state_line(self):
        code, out = self._run(row=False)
        self.assertEqual(code, 1)
        self.assertIn("State:   not found", out)

    def test_enabled_command(self):
        vpn.save_state({"enabled": False})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            vpn.cmd_enabled(dict(CFG))
        self.assertEqual(out.getvalue().strip(), "off")


class StopProfileTests(TempPathsMixin, unittest.TestCase):
    def test_already_disconnected_is_a_noop(self):
        row = {"id": "p1", "state": "inactive"}
        with mock.patch.object(vpn, "resolve_profile_id", return_value="p1"), \
                mock.patch.object(vpn, "get_profile", return_value=row), \
                mock.patch.object(vpn, "run_client") as client:
            self.assertEqual(vpn._stop_profile(dict(CFG)), 0)
        client.assert_not_called()

    def test_stop_failure_is_reported(self):
        row = {"id": "p1", "state": "active"}
        with mock.patch.object(vpn, "resolve_profile_id", return_value="p1"), \
                mock.patch.object(vpn, "get_profile", return_value=row), \
                mock.patch.object(vpn, "run_client", return_value=completed(1, stderr="denied")):
            self.assertEqual(vpn._stop_profile(dict(CFG)), 1)

    def test_stop_waits_until_inactive(self):
        rows = [{"id": "p1", "state": "active"}, {"id": "p1", "state": "exiting"},
                {"id": "p1", "state": "inactive"}]
        with mock.patch.object(vpn, "resolve_profile_id", return_value="p1"), \
                mock.patch.object(vpn, "get_profile", side_effect=rows), \
                mock.patch.object(vpn, "run_client", return_value=completed(0)), \
                mock.patch.object(vpn.time, "sleep", lambda *_: None):
            self.assertEqual(vpn._stop_profile(dict(CFG)), 0)


class ReachabilityTests(unittest.TestCase):
    def test_tcp_probe_short_circuits_ping(self):
        with mock.patch("socket.create_connection", return_value=mock.Mock()) as connect, \
                mock.patch.object(vpn.subprocess, "run") as run:
            self.assertTrue(vpn.PlatformOps().internet_ok())
        connect.assert_called_once()
        run.assert_not_called()

    def test_falls_back_to_ping(self):
        with mock.patch("socket.create_connection", side_effect=OSError), \
                mock.patch.object(vpn.shutil, "which", return_value="/sbin/ping"), \
                mock.patch.object(vpn.subprocess, "run", return_value=completed(0)):
            self.assertTrue(vpn.PlatformOps().internet_ok())
        with mock.patch("socket.create_connection", side_effect=OSError), \
                mock.patch.object(vpn.shutil, "which", return_value="/sbin/ping"), \
                mock.patch.object(vpn.subprocess, "run", return_value=completed(1)):
            self.assertFalse(vpn.PlatformOps().internet_ok())
        with mock.patch("socket.create_connection", side_effect=OSError), \
                mock.patch.object(vpn.shutil, "which", return_value="/sbin/ping"), \
                mock.patch.object(vpn.subprocess, "run", side_effect=OSError):
            self.assertFalse(vpn.PlatformOps().internet_ok())


class DaemonTests(TempPathsMixin, unittest.TestCase):
    """The watchdog loop: never dies, and respects user intent + sleep."""

    def _run_loop(self, clock=None, interrupt_on_sleep=1):
        """Run cmd_daemon until time.sleep is called `interrupt_on_sleep` times."""
        slept = {"n": 0}

        def fake_sleep(seconds):
            slept["n"] += 1
            if slept["n"] >= interrupt_on_sleep:
                raise KeyboardInterrupt("stop the loop")

        patchers = [mock.patch.object(vpn.time, "sleep", side_effect=fake_sleep)]
        if clock is not None:
            values = list(clock)
            patchers.append(mock.patch.object(
                vpn.time, "time", side_effect=lambda: values.pop(0) if values else 0.0))
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_manual_off_keeps_the_watchdog_down(self):
        vpn.save_state({"enabled": True, "user_action": "manual_off"})
        self._run_loop()
        with mock.patch.object(vpn, "resolve_profile_id") as profile, \
                mock.patch.object(vpn, "connect_profile") as connect:
            with self.assertRaises(KeyboardInterrupt):
                vpn.cmd_daemon(dict(CFG))
        profile.assert_not_called()
        connect.assert_not_called()

    def test_disabled_keeps_the_watchdog_down(self):
        vpn.save_state({"enabled": False, "user_action": "auto"})
        self._run_loop()
        with mock.patch.object(vpn, "resolve_profile_id") as profile, \
                mock.patch.object(vpn, "connect_profile") as connect:
            with self.assertRaises(KeyboardInterrupt):
                vpn.cmd_daemon(dict(CFG))
        profile.assert_not_called()
        connect.assert_not_called()

    def test_wake_is_detected_and_settled(self):
        vpn.save_state({"enabled": True, "user_action": "auto"})
        self._run_loop(clock=[0.0, 1000.0], interrupt_on_sleep=1)
        with mock.patch.object(vpn, "resolve_profile_id") as profile:
            with self.assertRaises(KeyboardInterrupt):
                vpn.cmd_daemon(dict(CFG))
        self.assertIn("wake detected", self.log_text())
        profile.assert_not_called()

    def test_survives_an_exception_and_keeps_running(self):
        vpn.save_state({"enabled": True, "user_action": "auto"})
        self._run_loop(interrupt_on_sleep=2)
        with mock.patch.object(vpn, "resolve_profile_id", side_effect=RuntimeError("boom")):
            with self.assertRaises(KeyboardInterrupt):
                vpn.cmd_daemon(dict(CFG))
        self.assertIn("daemon error: RuntimeError('boom')", self.log_text())

    def test_defers_when_there_is_no_internet(self):
        vpn.save_state({"enabled": True, "user_action": "auto"})
        self._run_loop(interrupt_on_sleep=1)
        ops = mock.Mock()
        ops.internet_ok.return_value = False
        with mock.patch.object(vpn, "resolve_profile_id", return_value="p1"), \
                mock.patch.object(vpn, "get_profile",
                                  return_value={"id": "p1", "state": "Inactive"}), \
                mock.patch.object(vpn, "get_ops", return_value=ops), \
                mock.patch.object(vpn, "connect_profile") as connect:
            with self.assertRaises(KeyboardInterrupt):
                vpn.cmd_daemon(dict(CFG))
        connect.assert_not_called()
        self.assertIn("no internet; deferring", self.log_text())

    def test_reconnects_when_down_and_reachable(self):
        vpn.save_state({"enabled": True, "user_action": "auto"})
        self._run_loop(interrupt_on_sleep=1)
        ops = mock.Mock()
        ops.internet_ok.return_value = True
        with mock.patch.object(vpn, "resolve_profile_id", return_value="p1"), \
                mock.patch.object(vpn, "get_profile",
                                  return_value={"id": "p1", "state": "Inactive"}), \
                mock.patch.object(vpn, "get_ops", return_value=ops), \
                mock.patch.object(vpn, "connect_profile",
                                  return_value=(0, "connected")) as connect:
            with self.assertRaises(KeyboardInterrupt):
                vpn.cmd_daemon(dict(CFG))
        connect.assert_called_once()
        self.assertIn("-> connecting p1", self.log_text())


class LogTests(TempPathsMixin, unittest.TestCase):
    def test_log_is_timestamped_and_appended(self):
        vpn.log("first")
        vpn.log("second")
        lines = self.log_path.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[0], r"^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\] first$")


if __name__ == "__main__":
    unittest.main()
