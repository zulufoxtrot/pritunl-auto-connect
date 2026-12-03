"""Tests for the tray: badge truthfulness, action intent, and icon rendering.

No real ``vpn`` invocation happens here: every test either patches
``tray.run_vpn``/``tray.status`` or replaces ``pystray`` with a fake. The log
path is redirected to a temporary file so the suite never writes to
``~/Library/Logs``.
"""

import contextlib
import io
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import has, load_tray  # noqa: E402

tray = load_tray()

HAVE_PIL = has("PIL")
IS_MAC = sys.platform == "darwin"
HAVE_OBJC = has("objc", "AppKit")


def info(state="unknown", enabled=True, ok=True, **extra):
    base = {"state": state, "enabled": enabled, "client": "10.2.0.109/16",
            "server": "54.77.128.76", "ok": ok, "stale": False}
    base.update(extra)
    return base


STATUS_OUTPUT = ("Profile: p1 (LinxoConnect)\nState:   Active\n"
                 "Client:  10.2.0.109/16\nServer:  54.77.128.76\n"
                 "Auto-reconnect: on")


class TrayTest(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.log_path = Path(self._tmp.name) / "log.txt"
        self.patches = [
            mock.patch.object(tray, "LOG_PATH", self.log_path),
            mock.patch.object(tray, "_last_note", {"text": ""}),
            mock.patch.object(tray, "_RENDER_CACHE", {}),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def log_text(self):
        return self.log_path.read_text() if self.log_path.exists() else ""


class StatusParsingTests(TrayTest):
    def test_parses_the_four_contract_lines(self):
        with mock.patch.object(tray, "run_vpn", return_value=STATUS_OUTPUT):
            got = tray.status()
        self.assertEqual(got["state"], "active")
        self.assertTrue(got["enabled"])
        self.assertTrue(got["ok"])
        self.assertEqual(got["client"], "10.2.0.109/16")
        self.assertEqual(got["server"], "54.77.128.76")

    def test_failed_probe_is_unknown_not_disconnected(self):
        with mock.patch.object(tray, "run_vpn", return_value="error: no config"):
            got = tray.status()
        self.assertFalse(got["ok"])
        self.assertEqual(got["state"], "unknown")
        self.assertEqual(tray.color_for(got), tray.GREY)  # not RED
        self.assertIn("unknown", tray.tooltip(got))

    def test_failed_probe_keeps_the_last_known_state(self):
        merged = tray.merge_info(info("active"), {"ok": False})
        self.assertEqual(merged["state"], "active")
        self.assertTrue(merged["stale"])
        self.assertEqual(tray.color_for(merged), tray.GREEN)
        self.assertIn("last known", tray.tooltip(merged))

    def test_probe_failure_is_logged_once_per_message(self):
        with mock.patch.object(tray, "run_vpn", return_value="error: nope"):
            tray.status()
            tray.status()
            tray.status()
        self.assertEqual(self.log_text().count("status probe failed"), 1)

    def test_colours(self):
        self.assertEqual(tray.color_for(info("active")), tray.GREEN)
        self.assertEqual(tray.color_for(info("connecting")), tray.YELLOW)
        self.assertEqual(tray.color_for(info("reconnecting")), tray.YELLOW)
        self.assertEqual(tray.color_for(info("inactive")), tray.RED)
        self.assertEqual(tray.color_for(info("active", enabled=False)), tray.GREY)
        self.assertEqual(tray.color_for(info("unknown", ok=False)), tray.GREY)

    def test_tooltip_says_what_is_happening(self):
        self.assertIn("connected", tray.tooltip(info("active")))
        self.assertIn("connecting", tray.tooltip(info("connecting")))
        self.assertIn("disconnected", tray.tooltip(info("inactive")))
        self.assertIn("disabled", tray.tooltip(info("active", enabled=False)))

    def test_log_note_never_raises(self):
        blocker = Path(self._tmp.name) / "blocker"
        blocker.write_text("x")
        with mock.patch.object(tray, "LOG_PATH", blocker / "log.txt"):
            tray.log_note("this must not raise")  # no exception, no output


class UpdateTests(unittest.TestCase):
    """A result may not contradict the click the user just made."""

    def setUp(self):
        self.state = {"info": info("inactive"), "gen": 2, "pending": True}

    def test_stale_generation_is_dropped(self):
        self.assertFalse(tray.accept_update(self.state, 1, info("inactive"), False))
        self.assertEqual(self.state["info"]["state"], "inactive")

    def test_probe_during_an_action_is_dropped(self):
        self.state["info"] = tray.with_state(self.state["info"], "connecting")
        self.assertFalse(tray.accept_update(self.state, 2, info("inactive"), False))
        self.assertEqual(self.state["info"]["state"], "connecting")
        self.assertEqual(tray.color_for(self.state["info"]), tray.YELLOW)

    def test_final_result_is_applied_and_clears_pending(self):
        self.assertTrue(tray.accept_update(self.state, 2, info("active"), True))
        self.assertFalse(self.state["pending"])
        self.assertEqual(self.state["info"]["state"], "active")
        self.assertEqual(tray.color_for(self.state["info"]), tray.GREEN)

    def test_final_failed_probe_keeps_state(self):
        self.assertTrue(tray.accept_update(self.state, 2, {"ok": False}, True))
        self.assertEqual(self.state["info"]["state"], "inactive")
        self.assertTrue(self.state["info"]["stale"])

    def test_with_state_keeps_addresses(self):
        merged = tray.with_state(info("active"), "disconnecting")
        self.assertEqual(merged["state"], "disconnecting")
        self.assertEqual(merged["client"], "10.2.0.109/16")
        self.assertFalse(merged["stale"])


class StatusPollerTests(unittest.TestCase):
    """The poller is the only owner of badge state; keep that contract."""

    def setUp(self):
        super().setUp()
        self.published = []
        self.probing = threading.Event()
        self.release = threading.Event()
        self.release.set()  # probes run straight through unless a test says stop

    def _status(self):
        self.probing.set()
        self.release.wait(5)
        return info("inactive")

    def _poller(self, interval=0.05):
        patcher = mock.patch.object(tray, "status", side_effect=self._status)
        patcher.start()
        self.addCleanup(patcher.stop)
        poller = tray.StatusPoller(
            lambda gen, inf, final: self.published.append((gen, inf)),
            interval=interval, fast_interval=interval)
        self.addCleanup(poller.stop)
        return poller

    def _wait_until(self, predicate, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return False

    def test_publishes_after_start(self):
        poller = self._poller()
        poller.start()
        self.assertTrue(self._wait_until(lambda: bool(self.published)),
                        "no update published")
        self.assertEqual(self.published[0][1]["state"], "inactive")

    def test_discards_a_probe_that_started_before_an_action(self):
        self.release.clear()          # hold the first probe mid-flight
        poller = self._poller()
        poller.start()
        self.assertTrue(self._wait_until(self.probing.is_set))
        stale_gen, _ = poller.snapshot()
        poller.begin_action()         # user clicks while it is in flight
        poller.end_action()
        self.release.set()            # the stale probe now finishes
        self.assertTrue(self._wait_until(lambda: bool(self.published)))
        generations = [gen for gen, _ in self.published]
        self.assertNotIn(stale_gen, generations,
                         "the probe that started before the click must never land")
        self.assertIn(stale_gen + 1, generations, "fresh probes must publish")

    def test_publishes_nothing_while_an_action_runs(self):
        poller = self._poller()
        poller.begin_action()
        poller.start()
        time.sleep(0.3)
        self.assertEqual(self.published, [])
        poller.end_action()
        poller.refresh()
        self.assertTrue(self._wait_until(lambda: bool(self.published)))

    def test_generation_advances_and_gates_publishing(self):
        poller = self._poller()
        first = poller.begin_action()
        poller.end_action()
        self.assertTrue(poller.is_current(first))
        second = poller.begin_action()
        self.assertEqual(second, first + 1)
        self.assertFalse(poller.is_current(second), "pending blocks publishing")
        poller.end_action()
        self.assertTrue(poller.is_current(second))
        self.assertFalse(poller.is_current(first), "old generation is dead")


class VpnCommandTests(unittest.TestCase):
    def test_prefers_the_script_itself(self):
        self.assertEqual(tray.vpn_command(), [tray.VPN])

    def test_falls_back_to_an_interpreter_when_not_executable(self):
        with mock.patch.object(tray.os, "access", return_value=False), \
                mock.patch.object(tray.sys, "executable", "/some/python3"):
            self.assertEqual(tray.vpn_command(), ["/some/python3", tray.VPN])

    def test_run_vpn_never_raises(self):
        with mock.patch.object(tray, "vpn_command", return_value=["/nope/vpn"]), \
                mock.patch.object(tray, "LOG_PATH", Path(tempfile.mkdtemp()) / "log"):
            out = tray.run_vpn("status")
        self.assertTrue(out.startswith("error:"))


@unittest.skipUnless(HAVE_PIL, "Pillow is needed to render icons")
class IconTests(TrayTest):
    def test_overlay_is_rendered_at_2x_with_a_status_dot(self):
        image = tray.make_overlay_image(tray.load_base(), tray.GREEN, True)
        self.assertEqual(image.size, (tray.RENDER, tray.RENDER))
        dot = int(tray.DOT * tray.RENDER / float(tray.ICON_SIZE))
        pixel = image.getpixel((tray.RENDER - dot // 2 - 2, dot // 2 + 2))
        self.assertEqual(pixel[:3], tray.GREEN)

    def test_overlay_is_cached_per_colour(self):
        first = tray.make_overlay_image(tray.load_base(), tray.RED, True)
        second = tray.make_overlay_image(tray.load_base(), tray.RED, True)
        self.assertIs(first, second)
        other = tray.make_overlay_image(tray.load_base(), tray.GREEN, True)
        self.assertIsNot(first, other)

    def test_disabled_overlay_is_slashed(self):
        enabled = tray.make_overlay_image(tray.load_base(), tray.GREEN, True)
        disabled = tray.make_overlay_image(tray.load_base(), tray.GREEN, False)
        self.assertNotEqual(enabled.tobytes(), disabled.tobytes())

    def test_icon_png_is_a_png(self):
        self.assertTrue(tray.render_icon_png(tray.GREEN, True).startswith(b"\x89PNG"))

    def test_about_icon_is_square_and_not_empty(self):
        from PIL import Image
        image = Image.open(io.BytesIO(tray.render_about_png()))
        self.assertEqual(image.size, (tray.ABOUT_ICON, tray.ABOUT_ICON))
        self.assertIsNotNone(image.convert("RGBA").getbbox())


@unittest.skipUnless(IS_MAC and HAVE_OBJC, "macOS/PyObjC only")
class AboutDialogTests(TrayTest):
    def test_dialog_uses_the_logo_not_the_python_app_icon(self):
        from AppKit import NSAlert, NSApplication, NSImage
        app = NSApplication.sharedApplication()
        alert = NSAlert.alloc().init()
        alert.setIcon_(NSImage.alloc().initWithData_(tray.render_about_png()))
        self.assertEqual(tuple(alert.icon().size()), (64.0, 64.0))
        self.assertNotEqual(alert.icon().TIFFRepresentation(),
                            app.applicationIconImage().TIFFRepresentation())


class FakeMenuItem:
    def __init__(self, text, action, default=False, checked=None):
        self._text, self.action, self.default, self._checked = text, action, default, checked
        self.icon = None

    @property
    def text(self):
        return self._text(self) if callable(self._text) else self._text

    @property
    def checked(self):
        return self._checked(self) if callable(self._checked) else self._checked


class FakeMenu:
    SEPARATOR = "<separator>"

    def __init__(self, *items):
        self.items = items


class FakeIcon:
    """Stand-in for pystray.Icon that clicks its own menu, in order."""

    def __init__(self, name, title=None, icon=None, menu=None):
        self.name = name
        self.title = title
        self.icon = icon
        self.menu = menu
        self.stopped = False
        self.about_settled = threading.Event()
        self.about_settled.set()  # tests clear it to wait for the About worker

    def items(self):
        return [i for i in self.menu.items if isinstance(i, FakeMenuItem)]

    def click(self, label):
        for item in self.items():
            if item.text == label:
                item.icon = self
                item.action(self, item)
                return item
        raise AssertionError("no menu item labelled {!r}: {}".format(
            label, [i.text for i in self.items()]))

    def wait_for(self, needle, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline and needle not in (self.title or ""):
            time.sleep(0.02)
        return self.title

    def run(self):
        labels = [i.text for i in self.items()]
        assert labels == ["Connect", "Auto-reconnect", "About…", "Quit"], labels
        self.click("Connect")
        self.wait_for("connected")
        auto = self.click("Auto-reconnect")
        self.wait_for("disabled")
        assert auto.checked is False
        self.click("About…")
        assert self.about_settled.wait(5), "About action never ran"
        self.click("Quit")

    def stop(self):
        self.stopped = True


class LinuxBackendTests(TrayTest):
    """Drive run_linux() through a fake pystray: menu wiring + actions."""

    def setUp(self):
        super().setUp()
        self.fake = types.ModuleType("pystray")
        self.fake.Menu, self.fake.MenuItem = FakeMenu, FakeMenuItem
        self.fake.MenuItem = FakeMenuItem
        self.created = []

        self.about_settled = threading.Event()

        def make_icon(name, title=None, icon=None, menu=None):
            made = FakeIcon(name, title, icon, menu)
            made.about_settled = self.about_settled
            self.created.append(made)
            return made

        self.fake.Icon = make_icon
        self._dict = mock.patch.dict(sys.modules, {"pystray": self.fake})
        self._dict.start()
        self.addCleanup(self._dict.stop)
        self.vpn_state = {"state": "inactive", "enabled": True}

    def fake_run_vpn(self, *args, **kwargs):
        command = args[0] if args else ""
        if command == "connect":
            self.vpn_state["state"] = "active"
        elif command == "disconnect":
            self.vpn_state["state"] = "inactive"
        elif command == "enable":
            self.vpn_state.update(enabled=True, state="active")
        elif command == "disable":
            self.vpn_state.update(enabled=False, state="inactive")
        if command == "status":
            return ("State:   {}\nClient:  10.2.0.109/16\nServer:  54.77.128.76\n"
                    "Auto-reconnect: {}".format(
                        self.vpn_state["state"],
                        "on" if self.vpn_state["enabled"] else "off"))
        return "ok"

    def test_menu_labels_and_actions(self):
        dialog = mock.Mock(side_effect=lambda: self.about_settled.set())
        with mock.patch.object(tray, "run_vpn", side_effect=self.fake_run_vpn), \
                mock.patch.object(tray, "make_overlay_image", return_value=object()), \
                mock.patch.object(tray, "show_about_dialog", dialog):
            self.assertEqual(tray.run_linux(), 0)
        dialog.assert_called_once()  # the About item reaches the dialog
        self.assertEqual(len(self.created), 1)
        icon = self.created[0]
        self.assertTrue(icon.stopped)
        self.assertEqual(icon.title, "VPN: disabled (auto-reconnect off)")


@unittest.skipUnless(IS_MAC and HAVE_OBJC, "macOS/PyObjC only")
class MacBackendTests(TrayTest):
    def test_quit_exits_cleanly_without_leaving_a_status_item(self):
        # The Quit menu item only sets the flag; the pump must then return 0 so
        # launchd does not treat it as a crash.
        quit_event = threading.Event()
        quit_event.set()
        with mock.patch.object(tray, "_should_quit", quit_event), \
                mock.patch.object(tray, "status", return_value=info("active")):
            self.assertEqual(tray.run_macos(), 0)
        self.assertNotIn("error", self.log_text())  # a clean exit logs nothing bad


class MainTests(TrayTest):
    def test_runs_the_platform_backend_and_logs_lifecycle(self):
        with mock.patch.object(tray, "IS_MAC", True), \
                mock.patch.object(tray, "run_macos", return_value=0) as run:
            self.assertEqual(tray.main(), 0)
        run.assert_called_once()
        log = self.log_text()
        self.assertIn("tray: starting", log)
        self.assertIn("tray: exiting", log)

    def test_missing_dependency_is_reported_not_raised(self):
        stderr = io.StringIO()
        with mock.patch.object(tray, "IS_MAC", False), \
                mock.patch.object(tray, "run_linux", side_effect=ImportError("no pystray")), \
                contextlib.redirect_stderr(stderr):
            self.assertEqual(tray.main(), 1)
        self.assertIn("pip install -r requirements.txt", stderr.getvalue())
        self.assertIn("missing dependency", self.log_text())

    def test_unexpected_failure_is_logged(self):
        stderr = io.StringIO()
        with mock.patch.object(tray, "IS_MAC", True), \
                mock.patch.object(tray, "run_macos", side_effect=RuntimeError("kaboom")), \
                contextlib.redirect_stderr(stderr):
            self.assertEqual(tray.main(), 1)
        self.assertIn("kaboom", stderr.getvalue())
        self.assertIn("fatal: RuntimeError('kaboom')", self.log_text())

    def test_quit_requested_is_logged(self):
        quit_event = threading.Event()
        quit_event.set()
        with mock.patch.object(tray, "IS_MAC", True), \
                mock.patch.object(tray, "run_macos", return_value=0), \
                mock.patch.object(tray, "_should_quit", quit_event):
            tray.main()
        self.assertIn("quit requested", self.log_text())


if __name__ == "__main__":
    unittest.main()
