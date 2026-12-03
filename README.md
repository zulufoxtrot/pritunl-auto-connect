# pritunl-auto-reconnect

<p align="center">
  <img src="docs/tray.png" alt="Tray screenshot" width="55%" style="border-radius:14px"/>
</p>

Using Pritunl with a VPN that does not allow auto-reconnect and has TOTP
auth? Tired of re-typing the OTP every time your laptop sleeps?

This app reconnects you automatically. You set the TOTP seed the first time,
then you can forget about it.

Works on Linux, in theory, and macOS.

## What it does

- Connects your Pritunl profile using your PIN plus a TOTP code.
  If the server rejects the code, it retries with a fresh one.
- Reconnects within about 15 seconds of an unexpected drop.
  It stays quiet while the machine sleeps or the tunnel is already working.
  It checks internet reachability before dialing.
- Lets you turn auto-reconnect on and off with one command or a tray toggle.
- Honors manual disconnect. When you click Disconnect, the watchdog stays
  down. It only reconnects on unexpected drops.
- Shows a menu-bar or system-tray icon. The menu has Connect, Disconnect,
  Auto-reconnect (ticked when on), About, and Quit. About shows the author
  and repo link.
- Can optionally power-cycle Wi-Fi if the tunnel fails repeatedly after wake.
  This is off by default and every attempt is logged.

## Supported platforms

- macOS. Uses launchd LaunchAgents and a native NSStatusItem icon.
- Linux and Ubuntu LTS. Uses systemd user units plus an autostart entry.
  The tray uses pystray with GTK or AppIndicator.

## Setup

1. Install the Pritunl client and import your profile.
   Confirm it with `pritunl-client list`.

2. Create the config file with your base32 TOTP secret.
   You get this secret from Pritunl OTP enrollment. It is the value encoded
   in the QR code.

   ```sh
   mkdir -p ~/.config/vpn-connector
   cp config.example.json ~/.config/vpn-connector/config.json
   $EDITOR ~/.config/vpn-connector/config.json
   chmod 600 ~/.config/vpn-connector/config.json
   ```

   Only `totp_secret` is required. `profile_id` is found automatically when
   one profile is registered. `pritunl_client` is found automatically.
   `pin` is optional. `auto_wifi_reset` defaults to false.

3. Install the tray dependencies. You only need this for the menu-bar UI.

   ```sh
   python3 -m pip install -r requirements.txt
   ```

   On macOS that installs PyObjC plus Pillow. On Linux it installs pystray
   plus Pillow. `vpn install --tray` checks that the interpreter it pins can
   import them, and refuses to install a tray that could not start.

   If `pip` refuses with `externally-managed-environment` (Homebrew, recent
   Debian and Ubuntu), use a venv and install with it, so the service units
   pin an interpreter that holds the dependencies:

   ```sh
   python3 -m venv ~/.local/share/vpn-connector/venv
   ~/.local/share/vpn-connector/venv/bin/pip install -r requirements.txt
   ~/.local/share/vpn-connector/venv/bin/python ./vpn install --tray
   ```

4. Install the service. Add `--tray` to also install the tray app.

   ```sh
   ./vpn install --tray
   ```

   With a venv, run it as `~/.local/share/vpn-connector/venv/bin/python
   ./vpn install --tray` instead, so the units pin that interpreter.

## Tray

The dot on the logo is the tunnel: green connected, amber connecting or
disconnecting, red disconnected, grey auto-reconnect off. While an action is
running the dot stays amber until the CLI answers, so it never flips back to
the state you just left.

The menu has Connect/Disconnect, an Auto-reconnect toggle (a tick means on),
About, and Quit. Quit stops the icon and leaves the watchdog running; it does
not restart on its own. If the tray crashes instead, launchd or systemd starts
it again.

## Commands

| Command            | Effect                                         |
|------------------|------------------------------------------------|
| `vpn connect`    | Connect using PIN plus TOTP                    |
| `vpn disconnect` | Disconnect                                     |
| `vpn status`     | Show state and auto-reconnect. Exit 0 if connected. |
| `vpn totp`       | Print the current TOTP code. `--copy` sends it to the clipboard. |
| `vpn enable`     | Enable auto-reconnect and connect now        |
| `vpn disable`    | Disable auto-reconnect and disconnect now    |
| `vpn enabled`    | Print whether auto-reconnect is on or off    |
| `vpn ensure`     | Connect if not connected and enabled         |
| `vpn daemon`     | Run the watchdog loop. Used by the service manager. |
| `vpn diag`       | Show routing, DNS, and reachability diagnostics |
| `vpn install`    | Install the service unit. `--tray` adds the tray. |
| `vpn uninstall`  | Remove the service, tray, and symlink        |

## Files

- Config: `~/.config/vpn-connector/config.json`. Mode 0600.
  See `config.example.json`.
- Runtime state: `~/.config/vpn-connector/state.json`
- macOS units: `~/Library/LaunchAgents/com.local.vpn-daemon.plist` and
  `com.local.vpn-tray.plist`
- Linux units: `~/.config/systemd/user/pritunl-auto-reconnect.service` and
  `pritunl-auto-reconnect-tray.service`
- Linux autostart: `~/.config/autostart/pritunl-auto-reconnect-tray.desktop`
- Log: macOS `~/Library/Logs/vpn-connector.log`. Linux
  `~/.local/state/vpn-connector.log`.

## Notes on the old no-internet-after-wake bug

The old watchdog read the wrong column from `pritunl-client list`. It read
TYPE as STATE, so it saw System instead of Active. It then re-ran start every
5 seconds even when the tunnel was already up. That left the default route and
DNS stale after wake. Parsing now maps columns by header name. The watchdog
waits while the state is active, connecting, or system. It also verifies
reachability before dialing. Run `vpn diag` after a wake to confirm routing and
DNS. Only enable `auto_wifi_reset` once diagnostics confirm the tunnel is at
fault.

## Development

Both files are plain scripts, so there is nothing to install to work on them.
The tests use the standard library's `unittest` plus coverage and ruff:

```sh
python3 -m pip install -r requirements-dev.txt
python3 -m unittest discover -s tests -t tests
python3 -m coverage run -m unittest discover -s tests -t tests && python3 -m coverage report
python3 -m ruff check tray.py tests
```

The suite never touches your config, state file, tunnel or service units:
`vpn install` and every `pritunl-client` call are stubbed, and state and log
paths point at a temporary directory. Tests that need Pillow or PyObjC skip
when those are absent, so the suite runs on a bare CI runner.

## Uninstall

```sh
vpn uninstall
```
