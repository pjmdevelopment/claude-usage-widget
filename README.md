# Claude & Codex Usage Widget

> **Unofficial community project.** Not affiliated with, endorsed by, or
> sponsored by Anthropic or OpenAI. "Claude" is a trademark of Anthropic.
> This tool uses your existing Claude Code and Codex logins and stores no
> secrets of its own.

A small always-on-top floating desktop widget for **Windows, macOS, and Linux**
that shows your **live Claude and Codex subscription usage**, with Codex
directly below Claude:

- **Current session** (the rolling 5-hour window) — % used + reset countdown.
- **Weekly limits** — "All models", plus any model-scoped limit (e.g. Fable),
  each with % used and reset time.
- **Codex limits** — session and weekly usage, plus any additional quota
  buckets returned by Codex, with % used and reset countdowns.
- Both providers refresh independently. If a refresh fails, the last successful
  values remain visible with an error and the time those values were fetched.

<p align="center">
  <img src="docs/screenshot.png" alt="Claude and Codex usage sections with percentages and reset countdowns (example data)" width="320">
</p>

The screenshot uses example data.

The numbers are **real**. They come from the authenticated usage endpoint that
Claude Code itself calls:

```
GET https://api.anthropic.com/api/oauth/usage
```

## Claude authentication

There is no public *API key* for subscription usage — it lives behind the
OAuth login used by the Claude app / Claude Code. This widget piggybacks on the
login **Claude Code has already stored on this machine**:

| Platform      | Where the token is read from                          |
| ------------- | ----------------------------------------------------- |
| Windows/Linux | `~/.claude/.credentials.json`                         |
| macOS         | login **Keychain**, service `Claude Code-credentials` |

The widget reads the OAuth access token from that source **fresh on every
refresh**. It never copies, caches, or transmits the token anywhere except in
the `Authorization` header of the request to `api.anthropic.com`. Because it
re-reads it each time, when Claude Code rotates the token in the background the
widget just keeps working.

> On macOS the widget shells out to the built-in `security` tool to read the
> Keychain item. The first time it does so, macOS may prompt you to allow
> access — click **Always Allow** so refreshes stay silent.

If you see an auth error, run Claude Code once (which refreshes the login) and
the widget will recover on its next refresh.

> **Requirement:** you must be logged in to Claude Code on this machine
> (`claude` CLI, run at least once). No login file → no data.

## Codex authentication

Install Codex and sign in with your **ChatGPT account** (for the CLI, run
`codex login`). The widget auto-detects `codex` on PATH, common installation
locations, or the executable bundled with the official VS Code extension.
If needed, set the full path to the Codex executable in **Settings**. This
field is an executable path, not a command with arguments.

The widget uses the documented
[`account/rateLimits/read` app-server method](https://learn.chatgpt.com/docs/app-server#6-rate-limits-chatgpt).
Codex handles its own credential storage and authentication, including your
configured `CODEX_HOME`. Each refresh starts a short-lived local app server,
reads limits, and stops it. It does not start a conversation or send a prompt.
No API key or access token needs to be pasted into the widget.

Subscription limits require a ChatGPT login; an API-key-only login cannot
provide these numbers. If a provider isn't installed or signed in, its section
shows setup guidance and the other provider continues working.

The widget never tries to sign in for you. If Codex isn't installed or isn't
signed in, the Codex section stops auto-refreshing (so Codex isn't started every
minute) until you click **Refresh now** or save **Settings**. If Codex reports a
rate limit, the widget waits 5 minutes before trying again.

## Download

Prebuilt standalone apps for each OS are attached to every
[GitHub Release](../../releases) — no Python needed:

- **Windows** — `ClaudeUsageWidget-windows.zip` → unzip → run `ClaudeUsageWidget.exe`.
- **macOS** — `ClaudeUsageWidget-macos.zip` → unzip → move `ClaudeUsageWidget.app`
  to Applications. The app is **unsigned**, so on first launch macOS Gatekeeper
  will block it: **right-click the app → Open → Open** (only needed once).
- **Linux** — `ClaudeUsageWidget-linux.tar.gz` → extract → `./ClaudeUsageWidget`.

Prefer to run from source? See **Setup** below.

## Setup

1. Install Python 3.10+.
2. In this folder:
   ```
   pip install -r requirements.txt
   python main.py        # or python3 main.py on macOS/Linux
   ```
3. Drag the widget anywhere. Right-click (or use the tray icon) for the menu:
   **Refresh now**, **Enable Claude** / **Enable Codex**, **View**, **Hide widget**,
   **Reset widget position**, **Settings**, **Show last API response**, **Quit**.

Untick **Enable Claude** or **Enable Codex** to hide that section and stop
checking it entirely, which is useful if you only use one of them.

**View → Docked to left/right edge** tucks the widget against the side of the
screen it's on, leaving a small tab. Click the tab to slide the usage card out
or back in, and drag the tab up or down to move it along the edge. To dock on
another monitor, switch to **View → Floating**, drag the widget to that
monitor, then dock again. **Reset widget position** returns to the floating view.

If the tray icon is present but the widget is missing, choose **Reset widget
position** to bring it onto your primary screen. Saved positions are also
checked automatically when the widget opens or your monitor layout changes,
so disconnecting a monitor won't leave it off-screen.

Settings lets you change the refresh interval (default 60s), point at a custom
Claude credentials path or Codex executable, and toggle **Start at login**.

The existing app filename and config directory are retained so upgrades keep
your settings. Config lives at `%APPDATA%\ClaudeUsageWidget\` (Windows),
`~/Library/Application Support/ClaudeUsageWidget/` (macOS), or
`~/.config/ClaudeUsageWidget/` (Linux).

## Building a standalone app

Run the build script for your platform — each calls PyInstaller and needs no
Python install to run the result. **Build on the platform you're targeting**
(a Mac app must be built on a Mac, etc.):

| Platform | Command      | Output                        |
| -------- | ------------ | ----------------------------- |
| Windows  | `build.bat`  | `dist\ClaudeUsageWidget.exe`  |
| macOS    | `./build.sh` | `dist/ClaudeUsageWidget.app`  |
| Linux    | `./build.sh` | `dist/ClaudeUsageWidget`      |

Tick **Start at login** in Settings to have it launch automatically. This adds
a single, easily-removed entry per platform — a registry Run key (Windows), a
LaunchAgent plist in `~/Library/LaunchAgents/` (macOS), or an XDG
`~/.config/autostart/*.desktop` file (Linux). The machine it runs on still
needs the corresponding provider installed and signed in.

> **Linux note:** the widget uses a system-tray icon. Most desktops show it out
> of the box; some GNOME setups need a "tray icon" / "AppIndicator" extension
> for the tray menu to appear. You can always right-click the widget itself for
> the same menu.

## Notes on the data

- Usage can lag slightly behind real-time; the session/weekly percentages and
  reset times mirror what the app shows.
- Bar colour follows the severity the API reports: blue = comfortable,
  amber = getting close, red = nearly exhausted. Codex colours use usage
  thresholds of 75% (amber) and 90% (red).
- **Usage credits** only appear once some have been spent. At 0% the row is
  hidden, as on Pro plans that aren't using credits.
- Use **Show last API response...** in the menu to see the raw JSON and
  sanity-check anything.

## Files

- `main.py` — PySide6 GUI and independent background refreshes for each provider.
- `codex_usage.py` — Codex executable discovery, app-server client, and quota parsing.
- `tests/test_codex_usage.py` — parser, protocol, timeout, and widget regression
  checks. Run with `python -m unittest discover -s tests -v`.
- `requirements.txt` — Python deps (PySide6, requests).
- `build.bat` (Windows) / `build.sh` (macOS + Linux) / `ClaudeUsageWidget.spec`
  — PyInstaller packaging.

## History

Earlier versions tried to approximate subscription limits with a *manual*
counter, because the data "had no API". It turns out it does — the OAuth
`/usage` endpoint above — so the manual tracker and the separate Admin-API
dollar-cost view were removed in favour of the real thing.

## License

[MIT](LICENSE) © PJM Development. Unofficial community project; not affiliated
with Anthropic or OpenAI.
