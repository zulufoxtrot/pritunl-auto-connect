#!/usr/bin/env python3
"""tray — cross-platform system-tray controller for the Pritunl watchdog.

Menu-bar (macOS) / system-tray (Linux) item showing VPN state with
Connect / Disconnect / Enable-auto-reconnect / Quit. All VPN actions shell out
to the sibling ``vpn`` CLI so there is a single source of truth for logic.

Install with ``./vpn install --tray`` (launchd job on macOS, systemd user unit
+ autostart entry on Linux), or run manually with ``python3 tray.py``.

Backends:
  * macOS — native NSStatusItem via PyObjC (runs on the main thread with the
    accessory activation policy; the pystray Cocoa backend crashes under
    launchd, so we do not use it here).
  * Linux — pystray (GTK AppIndicator / XEmbed), plus Pillow for icons.
"""

import io
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

HERE = Path(__file__).resolve().parent
VPN = str(HERE / "vpn")

APP_NAME = "Pritunl Auto-Reconnect"
AUTHOR = "zulufoxtrot"
REPO_URL = "https://github.com/zulufoxtrot/pritunl-auto-connect"
ABOUT_TEXT = "{}\n\nAuthor: {}\nRepo: {}".format(APP_NAME, AUTHOR, REPO_URL)

if IS_MAC:
    LOG_PATH = Path.home() / "Library" / "Logs" / "vpn-connector.log"
elif IS_LINUX:
    LOG_PATH = Path.home() / ".local" / "state" / "vpn-connector.log"
else:
    LOG_PATH = Path.home() / ".vpn-connector.log"

GREEN = (46, 204, 113)
RED = (231, 76, 60)
GREY = (127, 140, 141)
YELLOW = (241, 196, 15)
ICON_SIZE = 22
DOT = 11  # status dot diameter
ABOUT_ICON = 64  # About dialog icon, in points

POLL = 5       # steady-state refresh
POLL_FAST = 1  # while an action is in flight or the tunnel is mid-transition

# pritunl-client states that mean "mid-flight": amber dot, poll faster.
TRANSITIONAL = ("connecting", "reconnecting", "disconnecting", "exiting")

# Menu-item tags, so a click always does what its title promised even if the
# VPN flipped state while the menu was open.
TAG_CONNECT = 1
TAG_DISCONNECT = 2

ASSET_PATH = HERE / "assets" / "pritunl-base.png"

RENDER = ICON_SIZE * 2  # render at 2x for crisp Retina menu-bar icons

_should_quit = threading.Event()
_CONTROLLER = None
_RENDER_CACHE: Dict[Tuple[Tuple[int, int, int], bool], object] = {}
_last_note = {"text": ""}


def log_note(message: str) -> None:
    """Append a line to the shared log. Never raises: the tray must not die."""
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write("[{}] tray: {}\n".format(time.strftime("%Y-%m-%dT%H:%M:%S"), message))
    except Exception:
        pass


def log_once(message: str) -> None:
    """Log a message only when it changes, so a persistent fault stays quiet."""
    if message != _last_note["text"]:
        _last_note["text"] = message
        log_note(message)


def load_base():
    """Pritunl logo as a PIL image; None if Pillow/asset is missing."""
    try:
        from PIL import Image
        return Image.open(ASSET_PATH).convert("RGBA")
    except Exception:
        return None


def make_overlay_image(base, color, enabled: bool = True):
    """Pritunl logo + coloured status dot (optional slash when disabled).

    Rendered at ``RENDER`` px (2x) and scaled by the backend. Used by both
    the Linux (pystray/Pillow) and macOS (Pillow -> NSImage) backends.
    """
    from PIL import Image, ImageDraw
    key = (color, bool(enabled))
    cached = _RENDER_CACHE.get(key)
    if cached is not None:
        return cached
    if base is None:
        img = Image.new("RGBA", (RENDER, RENDER), (0, 0, 0, 0))
    else:
        img = base.resize((RENDER, RENDER), Image.LANCZOS).copy()
    d = ImageDraw.Draw(img)
    scale = RENDER / float(ICON_SIZE)
    dot = int(DOT * scale)
    m = int(1 * scale)                      # small margin from the edge
    x1 = RENDER - dot - m                   # top-right placement
    y1 = m
    d.ellipse([x1, y1, x1 + dot, y1 + dot], fill=color + (255,),
              outline=(255, 255, 255, 255), width=1)
    if not enabled:
        d.line([m, RENDER - m, RENDER - m, m], fill=(255, 255, 255, 255),
               width=max(1, int(2 * scale)))
    _RENDER_CACHE[key] = img
    return img


def _png_bytes(image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return bytes(buf.getvalue())


def render_icon_png(color, enabled: bool = True) -> bytes:
    """Status icon as PNG bytes (logo + dot); ObjC-circle fallback if Pillow
    is unavailable. Must be called on the main thread on macOS (NSImage)."""
    try:
        return _png_bytes(make_overlay_image(load_base(), color, enabled))
    except Exception:
        from AppKit import NSBezierPath, NSColor, NSMakePoint, NSMakeRect, NSImage
        image = NSImage.alloc().initWithSize_((ICON_SIZE, ICON_SIZE))
        image.lockFocus()
        # NSImage origin is bottom-left; top-right = high x, high y.
        rect = NSMakeRect(ICON_SIZE - DOT - 1, ICON_SIZE - DOT - 1, DOT, DOT)
        NSColor.colorWithSRGBRed_green_blue_alpha_(
            color[0] / 255.0, color[1] / 255.0, color[2] / 255.0, 1.0
        ).setFill()
        dot_path = NSBezierPath.bezierPathWithOvalInRect_(rect)
        dot_path.fill()
        NSColor.whiteColor().setStroke()
        dot_path.setLineWidth_(1.0)
        dot_path.stroke()
        if not enabled:
            NSColor.whiteColor().setStroke()
            p = NSBezierPath.bezierPath()
            p.moveToPoint_(NSMakePoint(1, 1))
            p.lineToPoint_(NSMakePoint(ICON_SIZE - 1, ICON_SIZE - 1))
            p.setLineWidth_(2.0)
            p.stroke()
        image.unlockFocus()
        return bytes(image.TIFFRepresentation().bytes().tobytes())


def render_about_png() -> bytes:
    """Plain Pritunl logo for the About dialog (no status dot)."""
    from PIL import Image
    base = load_base()
    if base is None:
        raise RuntimeError("missing {}".format(ASSET_PATH))
    return _png_bytes(base.resize((ABOUT_ICON, ABOUT_ICON), Image.LANCZOS))


# ---------------------------------------------------------------------------
# Shared CLI helpers (single source of truth = the ``vpn`` script)
# ---------------------------------------------------------------------------


def vpn_command() -> List[str]:
    """Command prefix used to shell out to ``./vpn``.

    Never rely on ``sys.executable``: the launchd job pins whichever
    interpreter ran ``vpn install``, and that path can vanish (Xcode/CLT
    upgrade, Homebrew python bump). When it did, every ``vpn status`` failed
    and the badge silently went wrong instead of saying "unknown". ``vpn`` is
    stdlib-only and carries its own shebang, so run it directly and keep the
    interpreter only as a fallback.
    """
    if os.access(VPN, os.X_OK):
        return [VPN]
    return [sys.executable or "/usr/bin/python3", VPN]


def run_vpn(*args: str, timeout: int = 30) -> str:
    """Run ``vpn ARGS`` and return combined output.

    ``timeout`` must be generous for connect/disconnect: the CLI itself polls
    for up to CONNECT_TIMEOUT and retries a rejected TOTP, so killing it early
    leaves a half-open tunnel *and* makes the badge disagree with reality.
    """
    try:
        r = subprocess.run(vpn_command() + list(args), capture_output=True,
                           text=True, timeout=timeout)
        out = ((r.stdout or "") + (r.stderr or "")).strip()
    except Exception as exc:
        out = "error: {!r}".format(exc)
    if out.lower().startswith("error:"):
        log_once("{} -> {}".format(args[0] if args else "", out))
    return out


def status(timeout: int = 20) -> Dict[str, object]:
    """Return {'state','enabled','client','server','ok'}.

    ``ok`` is False when no ``State:`` line came back (config error, missing
    pritunl-client, timeout). That means "unknown", never "disconnected":
    callers keep the last known state instead of flashing red.
    """
    out = run_vpn("status", timeout=timeout)
    info: Dict[str, object] = {"state": "unknown", "enabled": True,
                               "client": "", "server": "", "ok": False,
                               "stale": False}
    for line in out.splitlines():
        low = line.lower()
        if low.startswith("state:"):
            info["state"] = line.split(":", 1)[1].strip().lower() or "unknown"
            info["ok"] = True
        elif low.startswith("auto-reconnect:"):
            info["enabled"] = line.split(":", 1)[1].strip().lower() == "on"
        elif low.startswith("client:"):
            info["client"] = line.split(":", 1)[1].strip()
        elif low.startswith("server:"):
            info["server"] = line.split(":", 1)[1].strip()
    if not info["ok"]:
        log_once("status probe failed: {}".format(out.splitlines()[0] if out else "no output"))
    return info


def merge_info(prev: Dict[str, object], fresh: Dict[str, object]) -> Dict[str, object]:
    """Apply a fresh probe to what we already know.

    A failed probe only updates the auto-reconnect flag and marks the reading
    stale; the last known tunnel state is kept so a transient CLI error cannot
    repaint a healthy tunnel as disconnected.
    """
    if fresh.get("ok"):
        merged = dict(fresh)
        merged["stale"] = False
        return merged
    merged = dict(prev)
    merged["enabled"] = fresh.get("enabled", prev.get("enabled", True))
    merged["stale"] = True
    return merged


def with_state(info: Dict[str, object], state: str) -> Dict[str, object]:
    """Copy of ``info`` with an optimistic state (keeps client/server)."""
    merged = dict(info)
    merged["state"] = state
    merged["stale"] = False
    return merged


def accept_update(state: Dict[str, object], gen: int,
                  info: Dict[str, object], final: bool) -> bool:
    """Fold a queued probe result into ``state`` if it is still relevant.

    Two results are dropped: one produced before the last click (``gen``
    mismatch) and a non-final one while an action is in flight (``pending``).
    Together they stop the dot from contradicting the truth, or the click the
    user just made. Returns True when the badge should be repainted.
    """
    if gen != state.get("gen"):
        return False
    if state.get("pending") and not final:
        return False
    state["info"] = merge_info(state["info"], info)
    if final:
        state["pending"] = False
    return True


def tooltip(info: Dict[str, object]) -> str:
    if not info.get("enabled", True):
        return "VPN: disabled (auto-reconnect off)"
    state = str(info.get("state", "unknown"))
    if state == "active":
        base = "VPN: connected — {} via {}".format(
            info.get("client") or "?", info.get("server") or "?")
    elif state in TRANSITIONAL:
        base = "VPN: {}…".format(state)
    elif state == "unknown":
        base = "VPN: status unknown"
    else:
        base = "VPN: disconnected"
    if info.get("stale"):
        base += " (last known)"
    return base


def color_for(info: Dict[str, object]):
    if not info.get("enabled", True):
        return GREY
    state = str(info.get("state", "unknown"))
    if state == "active":
        return GREEN
    if state in TRANSITIONAL:
        return YELLOW
    if state == "unknown":
        return GREY  # we do not know — do not claim "down"
    return RED


class StatusPoller:
    """Background status refresher shared by both backends.

    Two rules keep the badge honest:
      * every user action bumps a generation, so a poll that started before the
        click can never overwrite the optimistic state the action set;
      * while an action is in flight nothing else is published, which stops the
        dot from flickering red mid-connect.
    """

    def __init__(self, on_update: Callable[[int, Dict[str, object], bool], None],
                 interval: int = POLL, fast_interval: int = POLL_FAST):
        self._on_update = on_update
        self._interval = interval
        self._fast = fast_interval
        self._lock = threading.Lock()
        self._gen = 0
        self._pending = False
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._state = "unknown"

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="vpn-status", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def refresh(self) -> None:
        """Ask for an immediate probe (after an action or a menu open)."""
        self._wake.set()

    def begin_action(self) -> int:
        with self._lock:
            self._gen += 1
            self._pending = True
            return self._gen

    def end_action(self) -> None:
        with self._lock:
            self._pending = False

    def snapshot(self) -> Tuple[int, bool]:
        with self._lock:
            return self._gen, self._pending

    def is_current(self, gen: int) -> bool:
        """True if ``gen`` is still the live generation and no action runs."""
        with self._lock:
            return gen == self._gen and not self._pending

    def _loop(self) -> None:
        while not self._stop.is_set():
            gen, pending = self.snapshot()
            if not pending:
                info = status()
                if self.is_current(gen):
                    self._state = str(info.get("state", "unknown"))
                    try:
                        self._on_update(gen, info, False)
                    except Exception as exc:
                        log_note("status update failed: {!r}".format(exc))
            delay = self._fast if (pending or self._state in TRANSITIONAL) else self._interval
            self._wake.wait(delay)
            self._wake.clear()


def show_about_dialog() -> None:
    """Linux about dialog via zenity/kdialog (falls back to stdout)."""
    if shutil.which("zenity"):
        cmd = ["zenity", "--info", "--title", APP_NAME, "--text", ABOUT_TEXT]
        if ASSET_PATH.exists():
            cmd.append("--window-icon={}".format(ASSET_PATH))
        subprocess.run(cmd, check=False)
        return
    if shutil.which("kdialog"):
        subprocess.run(["kdialog", "--title", APP_NAME, "--msgbox", ABOUT_TEXT], check=False)
        return
    print(ABOUT_TEXT)


# ---------------------------------------------------------------------------
# Linux backend: pystray + Pillow
# ---------------------------------------------------------------------------


def run_linux() -> int:
    import pystray

    base = load_base()
    info_lock = threading.Lock()
    initial: Dict[str, object] = {"state": "unknown", "enabled": True,
                                  "client": "", "server": "", "ok": False,
                                  "stale": False}
    current = {"info": initial}
    holder: Dict[str, object] = {}

    def snapshot() -> Dict[str, object]:
        with info_lock:
            return dict(current["info"])

    def apply(info: Dict[str, object], local: bool = False) -> None:
        """Paint icon + tooltip. ``local`` marks an optimistic, not-probed
        update (a click in progress) so it is applied verbatim."""
        with info_lock:
            if local:
                merged = dict(current["info"])
                merged.update(info)
            else:
                merged = merge_info(current["info"], info)
            current["info"] = merged
            merged = dict(merged)
        icon = holder.get("icon")
        if icon is None:
            return
        try:
            icon.icon = make_overlay_image(base, color_for(merged), bool(merged["enabled"]))
            icon.title = tooltip(merged)
        except Exception as exc:
            log_note("icon update failed: {!r}".format(exc))

    def on_update(gen: int, info: Dict[str, object], final: bool) -> None:
        # Re-check on the way in: a probe can finish microseconds after a
        # click bumped the generation, and that result must not win.
        if final or poller.is_current(gen):
            apply(info)

    poller = StatusPoller(on_update)

    def bg(fn) -> None:
        # pystray runs callbacks on the UI thread — never block it.
        def run():
            try:
                fn()
            except Exception as exc:
                log_note("action failed: {!r}".format(exc))
        threading.Thread(target=run, daemon=True).start()

    def act(cmd: str) -> None:
        def job() -> None:
            poller.begin_action()
            apply(with_state(snapshot(), "connecting" if cmd == "connect" else "disconnecting"),
                  local=True)
            fresh: Dict[str, object] = {"ok": False}
            try:
                run_vpn(cmd, timeout=120)
                fresh = status()
            finally:
                poller.end_action()
                apply(fresh)
                poller.refresh()
        bg(job)

    def toggle_auto() -> None:
        def job() -> None:
            want_off = bool(snapshot().get("enabled", True))
            poller.begin_action()
            apply({"enabled": not want_off}, local=True)
            fresh: Dict[str, object] = {"ok": False}
            try:
                run_vpn("disable" if want_off else "enable", timeout=120)
                fresh = status()
            finally:
                poller.end_action()
                apply(fresh)
                poller.refresh()
        bg(job)

    def build_menu():
        return pystray.Menu(
            pystray.MenuItem(
                lambda item: "Disconnect" if snapshot()["state"] == "active" else "Connect",
                lambda icon, item: act(
                    "disconnect" if snapshot()["state"] == "active" else "connect"),
                default=True,
            ),
            pystray.MenuItem(
                lambda item: "Auto-reconnect: {}".format(
                    "on" if snapshot()["enabled"] else "off"),
                lambda icon, item: toggle_auto(),
                checked=lambda item: bool(snapshot()["enabled"]),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("About…", lambda icon, item: bg(show_about_dialog)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit Tray", lambda icon, item: (
                _should_quit.set(), poller.stop(), icon.stop())),
        )

    info = snapshot()
    icon = pystray.Icon("vpn", title=tooltip(info),
                        icon=make_overlay_image(base, color_for(info), bool(info["enabled"])),
                        menu=build_menu())
    holder["icon"] = icon
    poller.start()
    icon.run()
    poller.stop()
    return 0


# ---------------------------------------------------------------------------
# macOS backend: NSStatusItem via PyObjC (main thread)
# ---------------------------------------------------------------------------


def run_macos() -> int:
    try:
        import objc  # noqa: F401  (ensures PyObjC bridges are installed)
        import queue
        from Foundation import NSObject
        from AppKit import (
            NSApplication,
            NSApplicationActivationPolicyAccessory,
            NSDate,
            NSDefaultRunLoopMode,
            NSImage,
            NSMenu,
            NSMenuItem,
            NSStatusBar,
            NSVariableStatusItemLength,
            NSAlert,
            NSWorkspace,
            NSURL,
        )
    except ImportError as exc:
        print("tray needs PyObjC on macOS ({}): pip install pyobjc-framework-Cocoa".format(exc),
              file=sys.stderr)
        log_note("cannot start: {}".format(exc))
        return 1

    # This Python/PyObjC build never delivers NSTimer callbacks nor
    # performSelectorOnMainThread:withObject: — so we run the run loop by hand
    # with nextEventMatchingMask:untilDate:inMode:dequeue: and marshal worker
    # results through a plain queue. All AppKit access stays on the main
    # thread; the worker thread only does blocking subprocess calls.
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    statusbar = NSStatusBar.systemStatusBar()
    item = statusbar.statusItemWithLength_(NSVariableStatusItemLength)
    button = item.button()  # create ON the main thread (layout engine)
    updates: "queue.Queue" = queue.Queue()
    stop = threading.Event()

    initial: Dict[str, object] = {"state": "unknown", "enabled": True,
                                  "client": "", "server": "", "ok": False,
                                  "stale": False}
    state: Dict[str, object] = {"info": initial, "gen": 0, "pending": False}

    image_cache: Dict[Tuple[Tuple[int, int, int], bool], object] = {}

    def image_for(info: Dict[str, object]):
        color = color_for(info)
        enabled = bool(info.get("enabled", True))
        key = (color, enabled)
        image = image_cache.get(key)
        if image is None:
            data = render_icon_png(color, enabled)
            image = NSImage.alloc().initWithData_(data)
            image.setSize_((ICON_SIZE, ICON_SIZE))
            image_cache[key] = image
        return image

    menu = NSMenu.alloc().init()
    connect_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        "Connect", "toggleConnect:", "")
    auto_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        "Auto-reconnect: on", "toggleAuto:", "")
    about_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("About…", "about:", "")
    # No key equivalent on Quit: a stray Cmd+Q used to take the menu-bar icon
    # down with it. Quitting is an explicit click now.
    quit_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Quit Tray", "quit:", "")

    def apply_info(info: Dict[str, object]) -> None:
        """Paint the menu-bar button and menu from one info dict."""
        if os.environ.get("TRAY_DEBUG"):
            print("apply_info state={} enabled={} stale={}".format(
                info.get("state"), info.get("enabled"), info.get("stale")), flush=True)
        try:
            button.setImage_(image_for(info))
            button.setToolTip_(tooltip(info))
        except Exception as exc:
            log_note("icon update failed: {!r}".format(exc))
        try:
            active = info.get("state") == "active"
            connect_item.setTitle_("Disconnect" if active else "Connect")
            connect_item.setTag_(TAG_DISCONNECT if active else TAG_CONNECT)
            connect_item.setEnabled_(not state["pending"])
            auto_item.setTitle_("Auto-reconnect: {}".format(
                "on" if info.get("enabled", True) else "off"))
            auto_item.setState_(1 if info.get("enabled", True) else 0)
            auto_item.setEnabled_(not state["pending"])
        except Exception as exc:
            log_note("menu update failed: {!r}".format(exc))

    def run_action(cmd: str, gen: int) -> None:
        def job() -> None:
            fresh: Dict[str, object] = {"ok": False}
            try:
                run_vpn(cmd, timeout=120)
                fresh = status()
            except Exception as exc:
                log_note("{} failed: {!r}".format(cmd, exc))
            finally:
                poller.end_action()
                updates.put((gen, fresh, True))
        threading.Thread(target=job, daemon=True).start()

    class Controller(NSObject):
        def toggleConnect_(self, sender):
            tag = int(sender.tag()) if sender is not None else 0
            if state["pending"]:
                return
            if tag in (TAG_CONNECT, TAG_DISCONNECT):
                want_disconnect = tag == TAG_DISCONNECT
            else:
                # No intent on the item: fall back to the freshest reading.
                want_disconnect = state["info"]["state"] == "active"
            cmd = "disconnect" if want_disconnect else "connect"
            gen = poller.begin_action()
            state["gen"] = gen
            state["pending"] = True
            state["info"] = with_state(state["info"],
                                       "disconnecting" if want_disconnect else "connecting")
            apply_info(state["info"])
            run_action(cmd, gen)

        def toggleAuto_(self, sender):
            if state["pending"]:
                return
            want_off = bool(state["info"].get("enabled", True))
            gen = poller.begin_action()
            state["gen"] = gen
            state["pending"] = True
            state["info"] = dict(state["info"], enabled=not want_off, stale=False)
            apply_info(state["info"])
            run_action("disable" if want_off else "enable", gen)

        def about_(self, sender):
            try:
                alert = NSAlert.alloc().init()
                alert.setMessageText_(APP_NAME)
                alert.setInformativeText_("Author: {}\nRepo: {}".format(AUTHOR, REPO_URL))
                try:
                    # Without this the dialog shows the generic Python/"app"
                    # icon, which looks broken for a menu-bar app.
                    alert.setIcon_(NSImage.alloc().initWithData_(render_about_png()))
                except Exception as exc:
                    log_note("about icon unavailable: {!r}".format(exc))
                alert.addButtonWithTitle_("Open Repo")
                alert.addButtonWithTitle_("Close")
                try:
                    app.activateIgnoringOtherApps_(True)
                except Exception:
                    pass
                if alert.runModal() == 1000:  # NSAlertFirstButtonReturn
                    NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_(REPO_URL))
            except Exception as exc:
                # A dialog failure must never take the menu-bar icon down.
                log_note("about dialog failed: {!r}".format(exc))

        def quit_(self, sender):
            stop.set()

    controller = Controller.alloc().init()
    global _CONTROLLER
    _CONTROLLER = controller  # keep the ObjC target alive

    connect_item.setTarget_(controller)
    auto_item.setTarget_(controller)
    about_item.setTarget_(controller)
    quit_item.setTarget_(controller)
    for piece in (connect_item, auto_item, NSMenuItem.separatorItem(),
                  about_item, NSMenuItem.separatorItem(), quit_item):
        menu.addItem_(piece)
    item.setMenu_(menu)  # built once; apply_info only edits the items

    poller = StatusPoller(lambda gen, info, final: updates.put((gen, info, final)))

    apply_info(initial)
    poller.start()

    def pump() -> None:
        while True:
            try:
                gen, info, final = updates.get_nowait()
            except queue.Empty:
                break
            if accept_update(state, gen, info, final):
                if final:
                    poller.refresh()  # converge immediately after an action
                apply_info(state["info"])
        event = app.nextEventMatchingMask_untilDate_inMode_dequeue_(
            0xFFFFFFFF, NSDate.dateWithTimeIntervalSinceNow_(0.2),
            NSDefaultRunLoopMode, True,
        )
        if event is not None:
            app.sendEvent_(event)

    # Main-thread event pump. Each iteration gets its own autorelease pool so
    # the AppKit objects created per tick (NSDate/NSEvent/NSImage) are drained
    # instead of accumulating over days. objc.autorelease_pool() keeps the
    # ownership right: draining an NSAutoreleasePool by hand and then letting
    # PyObjC release it again logged "pool has already been drained"
    # (double release) every poll.
    while not stop.is_set() and not _should_quit.is_set():
        try:
            with objc.autorelease_pool():
                pump()
        except Exception as exc:
            # Never die: log and keep pumping (same rule as cmd_daemon).
            log_note("event pump error: {!r}".format(exc))
            time.sleep(0.5)

    poller.stop()
    return 0


def main() -> int:
    log_note("starting ({} pid {})".format(sys.platform, os.getpid()))
    try:
        if IS_MAC:
            return run_macos()
        return run_linux()
    except ImportError as exc:
        log_note("missing dependency: {}".format(exc))
        print("tray needs pystray + Pillow ({}): pip install -r requirements.txt".format(exc),
              file=sys.stderr)
        return 1
    except Exception as exc:
        log_note("fatal: {!r}".format(exc))
        print("tray failed: {!r}".format(exc), file=sys.stderr)
        return 1
    finally:
        if _should_quit.is_set():
            log_note("quit requested")
        log_note("exiting")


if __name__ == "__main__":
    sys.exit(main())
