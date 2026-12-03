# AGENTS.md

Guidance for agents working in this repo.

## What this is

A two-file Python tool that keeps a Pritunl VPN tunnel up without re-typing
TOTP codes. There is no package, no build step, and no dependency manager for
the core. Tests use the stdlib's `unittest` (plus coverage and ruff as dev-only
tooling); see `tests/` and `requirements-dev.txt`.

- `vpn` — the CLI and the daemon. Extensionless Python script, **stdlib only**.
  This is the single source of truth for all VPN logic.
- `tray.py` — menu-bar / system-tray UI. Shells out to `./vpn` for every
  action, never imports it. Needs `pystray` + `Pillow` (Linux) and PyObjC
  (macOS).
- `README.md` — user-facing docs. Update it when you add or change a command,
  a config key, or an install path.
- `tests/` — `unittest` suite for both files, run with
  `python3 -m unittest discover -s tests -t tests`. No runtime dependency, and
  skips whatever GUI toolkit is missing.

## Ground rules

- **Never commit secrets.** `config.json` holds a live TOTP seed and PIN and is
  gitignored; only `config.example.json` is tracked. Do not print, log, or
  echo `totp_secret` values, and do not add it to `vpn diag` output. Keep
  config files at mode `0600`.
- **Never commit generated service files.** The launchd plists and systemd
  units are created by `vpn install` with absolute home paths baked in. They
  are gitignored, and one was previously committed by mistake. Generate them
  at install time only.
- Keep the core stdlib-only. If you reach for a third-party import in `vpn`,
  the answer is almost always `subprocess` plus the platform CLI.
- Do not install, uninstall, or restart the user's actual service
  (`./vpn install`, `uninstall`, `launchctl kickstart`, `systemctl --user`)
  unless explicitly asked. Those touch the live tunnel the user is relying on.

## Invariants that have caused real bugs — do not weaken them

1. **`state.json` is the only source of truth for user intent.** Two fields
   matter: `enabled` (auto-reconnect on/off) and `user_action`
   (`"auto"` vs `"manual_off"`). A manual Disconnect sets `manual_off` so the
   watchdog stays down and only unexpected drops trigger a reconnect. Any new
   path that stops or starts the profile must respect both fields, and must
   re-check them after a dial that failed (the user may have clicked
   Disconnect mid-connect).
2. **Never reconnect while in `DEFER_STATES`** (`active`, `connecting`,
   `system`, `reconnecting`, `exiting`, `disconnecting`). Reconnecting from
   `system` was the original "no internet after wake" bug: the daemon re-ran
   `start` every 5s on a healthy tunnel and left the default route and DNS
   stale. `system` means the machine is asleep — leave it alone.
3. **Parse `pritunl-client list` by header name, never by column index.** The
   same bug came from reading the TYPE column as STATE. If the header shifts,
   fix the mapping, not the index.
4. **Verify internet reachability before dialing.** A wake with no Wi-Fi yet
   should defer, not spam connection attempts. `auto_wifi_reset` stays opt-in,
   and every reset attempt gets logged.
5. **The daemon must never die.** `cmd_daemon`'s loop body is wrapped in
   `except Exception` on purpose; keep it that way.
6. **The tray must never lie and never die.** Two rules, both from real bugs:
   - Shell out to `./vpn` directly, never through `sys.executable`. The
     launchd job pins whatever interpreter ran `vpn install`, and that path
     can vanish (Xcode/CLT update, Homebrew bump). When it did, every
     `vpn status` failed and the badge reported "disconnected" for a healthy
     tunnel; the job then could not spawn at all (`exit code = 78: EX_CONFIG`).
   - The badge state has one owner: `StatusPoller` generations plus the
     `pending` flag. A probe that started before a click is discarded, and
     nothing overwrites the optimistic state while an action runs. A failed
     probe means "unknown" (grey, last known state kept), never "down".
   `run_macos`'s pump body is wrapped in `except Exception` for the same
   reason as the daemon, and it uses `objc.autorelease_pool()` — draining an
   `NSAutoreleasePool` by hand double-releases it and floods the log.

## Platform layout

All OS-specific behaviour lives behind `PlatformOps` with `MacOSOps` and
`LinuxOps` subclasses (`get_ops()`). Put new platform code there rather than
branching on `IS_MAC` in command functions. Per-platform constants
(`SERVICE_LABEL`, `LOG_PATH`, `DEFAULT_CLIENT`, ...) are set once near the top
of `vpn` for macOS / Linux / other.

The macOS tray deliberately does **not** use pystray: its Cocoa backend
crashes under launchd. `run_macos()` builds an `NSStatusItem` directly, pumps
the run loop by hand with `nextEventMatchingMask:...`, and marshals worker
results through a `queue` because this PyObjC build never delivers `NSTimer`
callbacks or `performSelectorOnMainThread`. Do not "simplify" that back to a
timer. All AppKit access stays on the main thread; background threads only do
blocking subprocess calls.

## Style

- Python 3, type hints using `typing.Dict/List/Optional/Tuple` (not builtin
  generics).
- `"{}".format(x)` is the dominant string-building style in `vpn`; match the
  file you are editing rather than converting existing code.
- Short module and function docstrings; comments only where the reason is
  non-obvious (timing, OS quirks, past bug).
- User-facing strings are plain sentences, in the imperative. Command output
  is one line where possible, since the tray parses `vpn status` by prefix
  (`state:`, `auto-reconnect:`, `client:`, `server:`) — do not reformat those
  four lines without updating `tray.status()`.

## How to verify

Run the suite first, then check the real CLI and report what you actually ran:

```sh
python3 -m unittest discover -s tests -t tests
python3 -m ruff check tray.py tests
```

The suite must stay hermetic: patch `vpn install`, `pritunl-client`, `launchctl`
and `systemctl`, and point `STATE_PATH`/`LOG_PATH`/`HOME` at a temp directory.
A test that dials the real tunnel or writes `~/Library/Logs` is a bug.

macOS alone is not enough — platform-branch attributes and CI's Ubuntu runner
have bitten twice. Run the Linux pass too:

```sh
docker run --rm -v "$PWD":/src:ro python:3.12-slim sh -c \
  'mkdir -p /work && cp -r /src/. /work && cd /work && python -m unittest discover -s tests -t tests'
```

The workflow runs 3.12 and 3.15 on `ubuntu-latest`. Keep the matrix versions to
what `actions/python-versions` can actually provision for that image.

Live checks:

```sh
python3 -c "import ast;ast.parse(open('vpn').read())"   # syntax check
python3 -c "import ast;ast.parse(open('tray.py').read())"
./vpn status        # exit 0 = connected; confirms the tray's parse contract
./vpn enabled
./vpn totp          # prints a code; never paste a real one into a commit
./vpn diag          # routing / DNS / reachability snapshot
tail -n 40 ~/Library/Logs/vpn-connector.log   # macOS; path differs on Linux
```

For daemon logic, prefer reasoning about the state machine plus reading the log
over live experiments: exercising it means taking the user's tunnel up and
down. If you do need a live run, ask first.

## Git

Commit messages use a `scope: summary` subject (`tray:`, `vpn:`, `docs:`,
`chore:`). Do not push without being asked.
