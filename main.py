"""
Claude & Codex Usage Widget
--------------------
A small always-on-top floating desktop widget (Windows, macOS, Linux) that
shows your live claude.ai / Claude Code subscription usage — the same
"Plan usage limits" data you see in the app:

  * Current session (5-hour window) utilisation + reset countdown
  * Weekly limits (all models, plus any model-scoped limits like Fable on
    Max 5x / Max 20x plans)
  * Usage credits (Pro plans bill Fable against a credit balance rather than
    a model-scoped weekly limit)

Codex subscription limits appear below Claude, using the local Codex app
server's account/rateLimits/read method and its existing ChatGPT login.
See codex_usage.py. Each provider refreshes independently and can be turned
off from the menu. If Codex isn't installed or signed in, its refreshes pause
until you click Refresh now.

The widget floats anywhere, or docks to the left/right screen edge as a small
tab that slides the card out when clicked (View in the menu).

The data comes from the authenticated OAuth usage endpoint that Claude Code
itself uses:

    GET https://api.anthropic.com/api/oauth/usage

We authenticate with the OAuth access token that Claude Code has already
stored on this machine. On Windows/Linux that lives in a file
(``~/.claude/.credentials.json``); on macOS it lives in the login Keychain
(service ``Claude Code-credentials``). Either way the token is read FRESH on
every refresh, so when Claude Code rotates it in the background the widget just
keeps working — we never cache or copy the secret ourselves.

Run directly with:  python main.py
Build a standalone app with build.bat (Windows) or build.sh (macOS/Linux).

Widget config (position, refresh interval) is stored per-platform:
  Windows: %APPDATA%\\ClaudeUsageWidget\\config.json
  macOS:   ~/Library/Application Support/ClaudeUsageWidget/config.json
  Linux:   ~/.config/ClaudeUsageWidget/config.json
"""

import sys
import os
import json
import time
import threading
import subprocess
from datetime import datetime, timezone

import requests
from codex_usage import CodexUsageError, read_codex_usage, parse_codex_limits
from PySide6.QtCore import (
    Qt, QTimer, Signal, QObject, QPoint, QRectF, QVariantAnimation, QEasingCurve,
)
from PySide6.QtGui import QPainter, QColor, QFont, QAction, QActionGroup, QIcon, QPixmap
from PySide6.QtWidgets import (
    QApplication, QWidget, QLabel, QVBoxLayout, QHBoxLayout, QMenu,
    QSystemTrayIcon, QDialog, QFormLayout, QLineEdit, QSpinBox,
    QPushButton, QPlainTextEdit, QCheckBox,
)

APP_NAME = "ClaudeUsageWidget"
ANTHROPIC_VERSION = "2023-06-01"
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"

IS_WINDOWS = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

# Where Claude Code keeps its OAuth tokens on Windows/Linux (a file). On macOS
# the token normally lives in the login Keychain instead — see read_oauth_token.
DEFAULT_CREDENTIALS_PATH = os.path.join(
    os.path.expanduser("~"), ".claude", ".credentials.json"
)

# macOS Keychain service name Claude Code stores its credentials under.
KEYCHAIN_SERVICE = "Claude Code-credentials"

# Severity -> bar colour. The API tells us the severity per limit so the
# colours track the app: blue when comfortable, amber when getting close,
# red when nearly exhausted.
SEVERITY_COLORS = {
    "normal": QColor(74, 158, 255),    # blue
    "warning": QColor(224, 160, 48),   # amber
    "critical": QColor(224, 85, 47),   # red-orange
}
DEFAULT_BAR_COLOR = QColor(74, 158, 255)

# Width of the usage card, and the docked view's edge tab.
PANEL_W = 280
DOCK_TAB_W = 18
DOCK_TAB_H = 84
DOCK_TAB_Y = 12          # tab offset from the top of the card
DOCK_ANIM_MS = 200
VIEW_MODES = ("floating", "dock_left", "dock_right")

# How long Codex waits after it reports a rate limit, in seconds.
CODEX_RATE_LIMIT_BACKOFF = 300


# --------------------------------------------------------------------------
# Config storage
# --------------------------------------------------------------------------

def config_dir():
    home = os.path.expanduser("~")
    if IS_WINDOWS:
        base = os.environ.get("APPDATA") or home
    elif IS_MAC:
        base = os.path.join(home, "Library", "Application Support")
    else:  # Linux / other Unix — follow the XDG base-dir spec.
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    path = os.path.join(base, APP_NAME)
    os.makedirs(path, exist_ok=True)
    return path


def config_path():
    return os.path.join(config_dir(), "config.json")


DEFAULT_CONFIG = {
    "refresh_seconds": 60,
    "pos_x": 60,
    "pos_y": 60,
    "credentials_path": DEFAULT_CREDENTIALS_PATH,
    "codex_executable": "",
    "start_at_login": False,
    "claude_enabled": True,
    "codex_enabled": True,
    "view_mode": "floating",   # or "dock_left" / "dock_right"
    "dock_y": None,            # top of the docked card; None = near the top
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    saved = {}
    if os.path.exists(config_path()):
        try:
            with open(config_path(), "r", encoding="utf-8") as f:
                saved = json.load(f)
        except Exception:
            saved = {}
    # Back-compat: earlier Windows-only builds used "start_with_windows".
    if "start_with_windows" in saved and "start_at_login" not in saved:
        saved["start_at_login"] = saved.pop("start_with_windows")
    cfg.update(saved)
    cfg.pop("start_with_windows", None)
    return cfg


def save_config(cfg):
    try:
        with open(config_path(), "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except Exception:
        pass


# --------------------------------------------------------------------------
# "Start at login" — cross-platform. Windows uses the registry Run key,
# macOS a LaunchAgent plist, Linux an XDG autostart .desktop file.
# --------------------------------------------------------------------------

def _launch_argv():
    """The command needed to relaunch this app.

    When frozen by PyInstaller ``sys.executable`` is the app itself; otherwise
    we invoke the current Python interpreter on this script."""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, os.path.abspath(__file__)]


def set_start_at_login(enabled: bool):
    try:
        if IS_WINDOWS:
            _set_autostart_windows(enabled)
        elif IS_MAC:
            _set_autostart_macos(enabled)
        elif IS_LINUX:
            _set_autostart_linux(enabled)
    except Exception:
        # Autostart is a convenience — never let it crash the app.
        pass


def _set_autostart_windows(enabled: bool):
    import winreg
    key = winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        r"Software\Microsoft\Windows\CurrentVersion\Run",
        0, winreg.KEY_SET_VALUE,
    )
    if enabled:
        argv = _launch_argv()
        cmd = " ".join(f'"{a}"' for a in argv)
        winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, cmd)
    else:
        try:
            winreg.DeleteValue(key, APP_NAME)
        except FileNotFoundError:
            pass
    winreg.CloseKey(key)


def _macos_plist_path():
    return os.path.join(
        os.path.expanduser("~"), "Library", "LaunchAgents",
        f"com.{APP_NAME.lower()}.plist",
    )


def _set_autostart_macos(enabled: bool):
    path = _macos_plist_path()
    if enabled:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        args_xml = "\n".join(
            f"        <string>{a}</string>" for a in _launch_argv()
        )
        plist = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0">\n'
            '<dict>\n'
            f'    <key>Label</key>\n    <string>com.{APP_NAME.lower()}</string>\n'
            '    <key>ProgramArguments</key>\n'
            f'    <array>\n{args_xml}\n    </array>\n'
            '    <key>RunAtLoad</key>\n    <true/>\n'
            '</dict>\n'
            '</plist>\n'
        )
        with open(path, "w", encoding="utf-8") as f:
            f.write(plist)
    elif os.path.exists(path):
        os.remove(path)


def _linux_desktop_path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config"
    )
    return os.path.join(base, "autostart", f"{APP_NAME}.desktop")


def _set_autostart_linux(enabled: bool):
    path = _linux_desktop_path()
    if enabled:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # Quote each argument so paths with spaces survive the Exec line.
        exec_cmd = " ".join(f'"{a}"' for a in _launch_argv())
        entry = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=Claude Usage Widget\n"
            f"Exec={exec_cmd}\n"
            "X-GNOME-Autostart-enabled=true\n"
            "Terminal=false\n"
        )
        with open(path, "w", encoding="utf-8") as f:
            f.write(entry)
    elif os.path.exists(path):
        os.remove(path)


# --------------------------------------------------------------------------
# OAuth token access — read fresh from Claude Code's credentials file.
# --------------------------------------------------------------------------

def _read_keychain_credentials():
    """macOS only: pull Claude Code's OAuth JSON out of the login Keychain.
    Returns the parsed dict, or None if unavailable."""
    if not IS_MAC:
        return None
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
            capture_output=True, text=True, timeout=10,
        )
        if out.returncode != 0 or not out.stdout.strip():
            return None
        return json.loads(out.stdout.strip())
    except Exception:
        return None


def read_oauth_token(credentials_path):
    """Return (token, error). Reads the source every call so a token rotated
    by Claude Code in the background is picked up automatically.

    Order of preference: the credentials file (Windows/Linux, and macOS if a
    file exists), then the macOS login Keychain."""
    data = None
    if os.path.exists(credentials_path):
        try:
            with open(credentials_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            return None, f"Can't read credentials: {e}"

    if data is None:
        data = _read_keychain_credentials()

    if data is None:
        if IS_MAC:
            return None, "Not logged in to Claude Code (no credentials file or Keychain entry)"
        return None, "Not logged in to Claude Code (no credentials file)"

    oauth = data.get("claudeAiOauth") or {}
    token = oauth.get("accessToken")
    if not token:
        return None, "No OAuth access token in credentials file"

    # Warn (but still try) if the token looks expired — Claude Code normally
    # refreshes it whenever it runs.
    expires_at = oauth.get("expiresAt")
    if isinstance(expires_at, (int, float)) and expires_at / 1000.0 < datetime.now(timezone.utc).timestamp():
        return token, "Token expired — run Claude Code once to refresh it"
    return token, None


# --------------------------------------------------------------------------
# Usage API client (runs in a background thread)
# --------------------------------------------------------------------------

# Bounds for how soon we auto-retry after a 429, in seconds.
RETRY_AFTER_MIN = 5
RETRY_AFTER_MAX = 60
RETRY_AFTER_DEFAULT = 15


def _parse_retry_after(response):
    """Seconds to wait before retrying a rate-limited request.

    Uses the ``Retry-After`` header when present (integer seconds), otherwise a
    sensible default, always clamped so we neither hammer the API nor stall."""
    raw = None
    try:
        raw = response.headers.get("Retry-After")
    except Exception:
        raw = None
    try:
        secs = int(float(raw)) if raw is not None else RETRY_AFTER_DEFAULT
    except (TypeError, ValueError):
        secs = RETRY_AFTER_DEFAULT
    return max(RETRY_AFTER_MIN, min(RETRY_AFTER_MAX, secs))


class UsageFetcher(QObject):
    # emits {"ok": bool, "error": str, "limits": [ ... ], "plan": str,
    #        "raw": str}
    finished = Signal(dict)

    def __init__(self, credentials_path: str):
        super().__init__()
        self.credentials_path = credentials_path

    def run(self):
        result = {"ok": False, "error": "", "limits": [], "plan": "", "raw": "",
                  "retry_after": None}

        token, err = read_oauth_token(self.credentials_path)
        if not token:
            result["error"] = err
            self.finished.emit(result)
            return
        # A soft warning (e.g. expired) still lets us try the request.
        soft_warning = err

        headers = {
            "Authorization": f"Bearer {token}",
            "anthropic-version": ANTHROPIC_VERSION,
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "ClaudeUsageWidget/2.0",
            "Accept": "application/json",
        }

        try:
            resp = requests.get(USAGE_URL, headers=headers, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            result["raw"] = json.dumps(data, indent=2)[:8000]
            result["limits"] = self._parse_limits(data)
            result["ok"] = True
            if soft_warning:
                result["error"] = soft_warning
        except requests.exceptions.HTTPError as e:
            body = ""
            try:
                body = e.response.text[:300]
            except Exception:
                pass
            code = e.response.status_code if e.response is not None else "?"
            if code == 401:
                result["error"] = "Auth rejected — run Claude Code to refresh login"
            elif code == 429:
                # Transient: the endpoint is rate-limiting us. Keep the last
                # good numbers on screen and quietly retry after the server's
                # hint (or a sensible default), capped so we never hammer.
                result["error"] = "Rate limited — retrying shortly"
                result["retry_after"] = _parse_retry_after(e.response)
            else:
                result["error"] = f"HTTP {code}: {body}"
        except Exception as e:
            result["error"] = f"{e}"

        self.finished.emit(result)

    @staticmethod
    def _parse_limits(data):
        """Turn the API's ``limits`` array into simple display rows.
        Falls back to the top-level five_hour/seven_day fields if needed."""
        rows = []

        def label_for(item):
            kind = item.get("kind", "")
            if kind == "session":
                return "Current session"
            if kind == "weekly_all":
                return "All models"
            if kind == "weekly_scoped":
                scope = item.get("scope") or {}
                model = (scope.get("model") or {}).get("display_name")
                return model or "Scoped weekly"
            return kind.replace("_", " ").title() or "Usage"

        limits = data.get("limits")
        if isinstance(limits, list) and limits:
            # Session limits first, then weekly, preserving API order within.
            # Credit-style entries are rendered by _credit_rows instead, so
            # they get amount formatting rather than a bare percentage.
            order = {"session": 0, "weekly": 1}
            for item in sorted(limits, key=lambda i: order.get(i.get("group"), 2)):
                if UsageFetcher._is_credit_item(item):
                    continue
                pct = item.get("percent")
                if pct is None:
                    continue
                rows.append({
                    "label": label_for(item),
                    "group": item.get("group", ""),
                    "percent": float(pct),
                    "severity": item.get("severity", "normal"),
                    "resets_at": item.get("resets_at"),
                })
            rows.extend(UsageFetcher._credit_rows(data))
            return rows

        # Fallback: older/simpler shape.
        for key, label, group in (
            ("five_hour", "Current session", "session"),
            ("seven_day", "All models", "weekly"),
        ):
            node = data.get(key) or {}
            if node.get("utilization") is not None:
                rows.append({
                    "label": label,
                    "group": group,
                    "percent": float(node["utilization"]),
                    "severity": "normal",
                    "resets_at": node.get("resets_at"),
                })
        rows.extend(UsageFetcher._credit_rows(data))
        return rows

    # ---- Usage credits (Pro plans bill Fable against a credit balance) ----

    @staticmethod
    def _is_credit_item(item):
        if not isinstance(item, dict):
            return False
        kind = str(item.get("kind", ""))
        return item.get("group") == "credits" or "credit" in kind

    @staticmethod
    def _credit_rows(data):
        """Find usage-credit balances anywhere in the response and turn them
        into display rows. The endpoint is undocumented, so we accept both a
        top-level credits block and credit-kind entries in ``limits``, under a
        few plausible key names."""
        candidates = []
        for key in ("usage_credits", "credits", "extra_usage", "credit_balance"):
            node = data.get(key)
            if isinstance(node, dict):
                candidates.append(node)
        limits = data.get("limits")
        if isinstance(limits, list):
            candidates.extend(i for i in limits if UsageFetcher._is_credit_item(i))

        rows = []
        for node in candidates:
            row = UsageFetcher._credit_row(node)
            if row:
                rows.append(row)
        return rows

    @staticmethod
    def _credit_row(node):
        def num(*keys):
            for k in keys:
                v = node.get(k)
                if isinstance(v, (int, float)):
                    return float(v)
            return None

        used = num("used", "consumed", "spent")
        remaining = num("remaining", "balance", "available")
        total = num("total", "granted", "allowance", "limit")
        if total is None and used is not None and remaining is not None:
            total = used + remaining
        if used is None and total is not None and remaining is not None:
            used = total - remaining

        percent = num("percent", "utilization")
        if percent is None and used is not None and total:
            percent = used / total * 100.0
        if percent is None:
            return None
        percent = max(0.0, min(100.0, percent))
        if percent <= 0:
            # Nothing spent: credits aren't in use on this plan, so hide the
            # row rather than show an empty bar (the Claude app does the same).
            return None

        severity = node.get("severity")
        if severity not in SEVERITY_COLORS:
            severity = (
                "critical" if percent >= 90
                else "warning" if percent >= 75
                else "normal"
            )

        unit = str(node.get("unit") or node.get("currency") or "").lower()

        def fmt(v):
            if v is None:
                return None
            if unit in ("usd_cents", "cents", "cent"):
                return f"${v / 100:.2f}"
            if unit in ("usd", "dollars"):
                return f"${v:.2f}"
            return f"{v:g}"

        if used is not None and total is not None:
            pct_text = f"{fmt(used)} of {fmt(total)}"
        elif remaining is not None:
            pct_text = f"{fmt(remaining)} left"
        else:
            pct_text = None  # UsageRow falls back to "N% used"

        return {
            "label": "Usage credits",
            "group": "credits",
            "percent": percent,
            "pct_text": pct_text,
            "severity": severity,
            "resets_at": node.get("resets_at"),
        }


# --------------------------------------------------------------------------
# A small custom progress bar (rounded, coloured by severity)
# --------------------------------------------------------------------------

class CodexUsageFetcher(QObject):
    finished = Signal(dict)

    def __init__(self, executable=""):
        super().__init__()
        self.executable = executable

    def run(self):
        result = {"ok": False, "error": "", "limits": [], "plan": "", "raw": "",
                  "retry_after": None, "paused": False}
        try:
            data = read_codex_usage(self.executable)
            result["raw"] = json.dumps(data, indent=2)[:8000]
            result["limits"], result["plan"] = parse_codex_limits(data)
            result["ok"] = True
            if not result["limits"]:
                result["error"] = "No subscription limits reported — use a ChatGPT login in Codex"
        except CodexUsageError as error:
            result["error"] = str(error)
            # Not installed / not signed in won't fix itself, so stop starting
            # Codex every refresh until the user clicks Refresh now.
            result["paused"] = error.kind in ("auth", "missing")
            if error.kind == "rate_limit":
                result["retry_after"] = CODEX_RATE_LIMIT_BACKOFF
        except Exception:
            result["error"] = "Couldn't read Codex usage — update Codex and retry"
        self.finished.emit(result)


class UsageBar(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._percent = 0.0
        self._color = DEFAULT_BAR_COLOR
        self.setFixedHeight(6)
        self.setMinimumWidth(120)

    def set_value(self, percent, color):
        self._percent = max(0.0, min(100.0, float(percent)))
        self._color = color
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = self.rect()
        radius = r.height() / 2

        # Track
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 28))
        p.drawRoundedRect(r, radius, radius)

        # Fill
        if self._percent > 0:
            w = int(r.width() * self._percent / 100.0)
            w = max(w, r.height())  # keep the rounded cap visible for tiny values
            fill = r.adjusted(0, 0, -(r.width() - w), 0)
            p.setBrush(self._color)
            p.drawRoundedRect(fill, radius, radius)


# --------------------------------------------------------------------------
# One labelled usage row: title + "N% used" on top, bar below, reset text.
# --------------------------------------------------------------------------

class UsageRow(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        self.title = QLabel("—")
        self.title.setTextFormat(Qt.PlainText)
        self.title.setWordWrap(True)
        self.title.setStyleSheet("color: #E8E6E1; font-size: 12px; font-weight: 600;")
        self.pct = QLabel("")
        self.pct.setStyleSheet("color: #C9C6C0; font-size: 12px;")
        self.pct.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        top.addWidget(self.title)
        top.addStretch(1)
        top.addWidget(self.pct)
        layout.addLayout(top)

        self.bar = UsageBar()
        layout.addWidget(self.bar)

        self.reset = QLabel("")
        self.reset.setStyleSheet("color: #8A8782; font-size: 10px;")
        layout.addWidget(self.reset)

    def update_from(self, row):
        self.title.setText(row["label"])
        pct = row["percent"]
        self.pct.setText(row.get("pct_text") or f"{pct:.0f}% used")
        color = SEVERITY_COLORS.get(row.get("severity", "normal"), DEFAULT_BAR_COLOR)
        self.bar.set_value(pct, color)
        self.reset.setText(self._reset_text(row.get("resets_at")))

    @staticmethod
    def _reset_text(resets_at):
        if not resets_at:
            return ""
        try:
            target = datetime.fromisoformat(resets_at)
        except Exception:
            return ""
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        delta = target - datetime.now(timezone.utc)
        secs = int(delta.total_seconds())
        if secs <= 0:
            return "Resetting…"
        days, rem = divmod(secs, 86400)
        hours, rem = divmod(rem, 3600)
        mins, _ = divmod(rem, 60)
        if days > 0:
            return f"Resets in {days}d {hours}h"
        if hours > 0:
            return f"Resets in {hours}h {mins}m"
        return f"Resets in {mins}m"


# --------------------------------------------------------------------------
# Settings dialog
# --------------------------------------------------------------------------

class UsageSection(QWidget):
    """One provider's display, refresh state, and rate-limit cooldown."""

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self.fetching = False
        self.cooldown_until = 0.0
        # Set when the provider needs the user to act (sign in, install).
        # Timed refreshes skip a paused section; a manual refresh resumes it.
        self.paused = False
        self.last_raw = ""
        self.last_limits = []
        self.rows = []
        self.last_updated = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        header = QHBoxLayout()
        title_label = QLabel(title)
        title_label.setStyleSheet("color: #E8E6E1; font-weight: 700; font-size: 13px;")
        self.plan_label = QLabel("")
        self.plan_label.setTextFormat(Qt.PlainText)
        self.plan_label.setStyleSheet("color: #8A8782; font-size: 11px;")
        header.addWidget(title_label)
        header.addStretch(1)
        header.addWidget(self.plan_label)
        layout.addLayout(header)
        self.rows_box = QVBoxLayout()
        self.rows_box.setSpacing(12)
        layout.addLayout(self.rows_box)
        self.status_label = QLabel("Loading…")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color: #8A8782; font-size: 10px;")
        layout.addWidget(self.status_label)

    def fetch(self, fetcher, manual=False):
        if self.fetching:
            return
        if self.paused and not manual:
            return
        self.paused = False
        remaining = self.cooldown_until - time.monotonic()
        if remaining > 0:
            self.status_label.setText(f"Rate limited — waiting {int(remaining) + 1}s")
            return
        self.fetching = True
        self.status_label.setText("Refreshing…")
        fetcher.finished.connect(self.on_result)
        self._fetcher_ref = fetcher
        threading.Thread(target=fetcher.run, daemon=True).start()

    def on_result(self, result):
        self.fetching = False
        self.last_raw = result.get("raw") or self.last_raw
        if result["ok"]:
            self.cooldown_until = 0.0
            self.last_limits = result.get("limits", [])
            self.plan_label.setText(result.get("plan", ""))
            while len(self.rows) < len(self.last_limits):
                row = UsageRow()
                self.rows.append(row)
                self.rows_box.addWidget(row)
            for i, row in enumerate(self.rows):
                row.setVisible(i < len(self.last_limits))
                if i < len(self.last_limits):
                    row.update_from(self.last_limits[i])
            self.last_updated = datetime.now().strftime("%H:%M:%S")
            self.status_label.setText(result.get("error") or f"Updated {self.last_updated}")
        else:
            error = result.get("error", "Unknown error")
            if self.last_updated:
                error += f"\nShowing data from {self.last_updated}"
            if result.get("paused"):
                self.paused = True
                error += "\nPaused until you click Refresh now"
            self.status_label.setText(error)
            if result.get("retry_after"):
                self.cooldown_until = time.monotonic() + result["retry_after"]
        # Let Qt process visibility/word-wrap changes before shrinking/growing.
        QTimer.singleShot(0, self._relayout_window)

    def _relayout_window(self):
        window = self.window()
        if hasattr(window, "relayout"):
            window.relayout()
        else:
            window.adjustSize()

    def retick(self):
        for widget, row in zip(self.rows, self.last_limits):
            widget.reset.setText(UsageRow._reset_text(row.get("resets_at")))


class SettingsDialog(QDialog):
    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Claude & Codex Usage Widget – Settings")
        self.cfg = cfg
        self.setMinimumWidth(420)

        layout = QFormLayout(self)

        self.refresh_spin = QSpinBox()
        self.refresh_spin.setRange(15, 3600)
        self.refresh_spin.setSingleStep(15)
        self.refresh_spin.setValue(cfg.get("refresh_seconds", 60))
        layout.addRow("Refresh every (seconds):", self.refresh_spin)

        self.creds_edit = QLineEdit(cfg.get("credentials_path", DEFAULT_CREDENTIALS_PATH))
        layout.addRow("Claude Code credentials:", self.creds_edit)

        note = QLabel(
            "Uses the OAuth login Claude Code already stored on this machine.\n"
            "If usage shows an auth error, run Claude Code once to refresh it."
        )
        note.setStyleSheet("color: #888; font-size: 11px;")
        layout.addRow(note)

        self.codex_edit = QLineEdit(cfg.get("codex_executable", ""))
        self.codex_edit.setPlaceholderText("Auto-detect Codex")
        layout.addRow("Codex executable:", self.codex_edit)
        codex_note = QLabel(
            "Uses your existing ChatGPT login in Codex.\n"
            "Leave blank to auto-detect, or enter the path to Codex."
        )
        codex_note.setStyleSheet("color: #888; font-size: 11px;")
        layout.addRow(codex_note)

        self.startup_check = QCheckBox("Start at login")
        self.startup_check.setChecked(cfg.get("start_at_login", False))
        layout.addRow(self.startup_check)

        btn_row = QHBoxLayout()
        save_btn = QPushButton("Save")
        save_btn.clicked.connect(self.accept)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(save_btn)
        btn_row.addWidget(cancel_btn)
        layout.addRow(btn_row)

    def apply_to_config(self):
        self.cfg["refresh_seconds"] = self.refresh_spin.value()
        self.cfg["credentials_path"] = self.creds_edit.text().strip() or DEFAULT_CREDENTIALS_PATH
        self.cfg["codex_executable"] = self.codex_edit.text().strip()
        self.cfg["start_at_login"] = self.startup_check.isChecked()
        return self.cfg


# --------------------------------------------------------------------------
# The floating widget itself
# --------------------------------------------------------------------------

def visible_widget_position(frame, screens, primary):
    """Keep the whole widget in a screen's work area, including negative origins."""
    if not screens or any(area.contains(frame) for area in screens):
        return frame.topLeft()

    def overlap(area):
        intersection = area.intersected(frame)
        return max(0, intersection.width()) * max(0, intersection.height())

    target = max(screens, key=overlap)
    if overlap(target) == 0:
        target = primary
        x, y = target.x() + 60, target.y() + 60
    else:
        x, y = frame.x(), frame.y()
    return QPoint(
        max(target.left(), min(x, target.right() - frame.width() + 1)),
        max(target.top(), min(y, target.bottom() - frame.height() + 1)),
    )


class Panel(QWidget):
    """The rounded dark card that holds the provider sections."""

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setBrush(QColor(24, 24, 24, 230))
        painter.setPen(QColor(255, 255, 255, 30))
        painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 14, 14)


class DockTab(QWidget):
    """The handle left on the screen edge in the docked view.

    Click it to slide the card out or back in; drag it up or down to move it
    along the edge."""

    clicked = Signal()
    dragged = Signal(int)   # vertical movement in pixels
    released = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.side = "right"
        self.expanded = False
        self.setFixedSize(DOCK_TAB_W, DOCK_TAB_H)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("Click to show or hide usage · drag to move")
        self._press_y = None
        self._last_y = None
        self._dragging = False

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._press_y = self._last_y = event.globalPosition().toPoint().y()
            self._dragging = False

    def mouseMoveEvent(self, event):
        if self._press_y is None:
            return
        y = event.globalPosition().toPoint().y()
        if not self._dragging and abs(y - self._press_y) >= QApplication.startDragDistance():
            self._dragging = True
        if self._dragging:
            self.dragged.emit(y - self._last_y)
            self._last_y = y

    def mouseReleaseEvent(self, event):
        if self._press_y is None:
            return
        was_drag = self._dragging
        self._press_y = None
        self._dragging = False
        if was_drag:
            self.released.emit()
        else:
            self.clicked.emit()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        radius = 8
        # Round only the corners facing away from the screen edge: extend the
        # shape past the edge side so those corners are clipped off.
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        r = r.adjusted(0, 0, radius, 0) if self.side == "right" else r.adjusted(-radius, 0, 0, 0)
        p.setBrush(QColor(24, 24, 24, 230))
        p.setPen(QColor(255, 255, 255, 40))
        p.drawRoundedRect(r, radius, radius)
        # The arrow points the way the card will move on click.
        points_left = (self.side == "right") != self.expanded
        p.setPen(QColor(201, 198, 192))
        f = QFont()
        f.setBold(True)
        f.setPointSize(11)
        p.setFont(f)
        p.drawText(self.rect(), Qt.AlignCenter, "‹" if points_left else "›")
        p.end()


class UsageWidget(QWidget):
    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        if self.cfg.get("view_mode") not in VIEW_MODES:
            self.cfg["view_mode"] = "floating"
        self._drag_pos = None
        # Docked view: how far the card is slid out (0 = tucked away, 1 = out).
        self._reveal = 0.0
        self._reveal_target = 0.0
        self._dock_top = 0

        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.move(self.cfg.get("pos_x", 60), self.cfg.get("pos_y", 60))

        self._dock_anim = QVariantAnimation(self)
        self._dock_anim.setDuration(DOCK_ANIM_MS)
        self._dock_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._dock_anim.valueChanged.connect(self._set_reveal)

        self._build_ui()
        self._build_tray()
        self._apply_service_visibility()
        self._apply_view_mode()
        app = QApplication.instance()
        app.screenAdded.connect(self._watch_screen)
        app.screenRemoved.connect(self.ensure_visible_position)
        for screen in app.screens():
            self._watch_screen(screen)

        self.refresh_timer = QTimer(self)
        self.refresh_timer.timeout.connect(self.fetch_usage)
        self._apply_refresh_interval()

        # Re-render reset countdowns every 30s without hitting the API.
        self.tick_timer = QTimer(self)
        self.tick_timer.timeout.connect(self._retick)
        self.tick_timer.start(30 * 1000)

        self.fetch_usage()

    # ---- UI -------------------------------------------------------------

    def _build_ui(self):
        self.panel = Panel(self)
        self.panel.setFixedWidth(PANEL_W)
        self.root = QVBoxLayout(self.panel)
        self.root.setContentsMargins(16, 14, 16, 14)
        self.root.setSpacing(10)

        self.claude_section = UsageSection("Claude", self.panel)
        self.root.addWidget(self.claude_section)
        self.divider = QWidget()
        self.divider.setFixedHeight(1)
        self.divider.setStyleSheet("background: rgba(255, 255, 255, 30);")
        self.root.addWidget(self.divider)
        self.codex_section = UsageSection("Codex", self.panel)
        self.root.addWidget(self.codex_section)
        self.empty_label = QLabel("No services enabled.\nRight-click to turn Claude or Codex on.")
        self.empty_label.setStyleSheet("color: #8A8782; font-size: 11px;")
        self.root.addWidget(self.empty_label)

        self.tab = DockTab(self)
        self.tab.clicked.connect(self.toggle_dock)
        self.tab.dragged.connect(self._drag_dock)
        self.tab.released.connect(lambda: save_config(self.cfg))

    def _panel_height(self):
        layout = self.panel.layout()
        layout.activate()
        if self.panel.hasHeightForWidth():
            return self.panel.heightForWidth(PANEL_W)
        return self.panel.sizeHint().height()

    def relayout(self):
        """Size the window to the card's content for the current view."""
        self.panel.resize(PANEL_W, self._panel_height())
        if self._docked():
            self._apply_dock_geometry()
        else:
            self.panel.move(0, 0)
            self.resize(self.panel.size())

    # ---- Services ---------------------------------------------------------

    def _apply_service_visibility(self):
        claude = bool(self.cfg.get("claude_enabled", True))
        codex = bool(self.cfg.get("codex_enabled", True))
        self.claude_section.setVisible(claude)
        self.codex_section.setVisible(codex)
        self.divider.setVisible(claude and codex)
        self.empty_label.setVisible(not (claude or codex))
        self._update_menu_state()
        QTimer.singleShot(0, self.relayout)

    def set_service_enabled(self, name, enabled):
        self.cfg[f"{name}_enabled"] = bool(enabled)
        save_config(self.cfg)
        self._apply_service_visibility()
        if enabled:
            self._fetch_service(name, manual=True)

    # ---- View mode: floating card or docked to a screen edge -------------

    def _docked(self):
        return self.cfg.get("view_mode") in ("dock_left", "dock_right")

    def set_view_mode(self, mode):
        if mode not in VIEW_MODES:
            return
        was_docked = self._docked()
        if not was_docked:
            self._save_position()   # remember where the floating card was
        self.cfg["view_mode"] = mode
        if self._docked() and not was_docked:
            self.cfg["dock_y"] = self.y()   # dock level with the card
        save_config(self.cfg)
        self._apply_view_mode()

    def _apply_view_mode(self):
        self._dock_anim.stop()
        docked = self._docked()
        self.tab.setVisible(docked)
        if docked:
            self.tab.side = "left" if self.cfg["view_mode"] == "dock_left" else "right"
            self._reveal = self._reveal_target = 0.0
            self.tab.expanded = False
            self.tab.update()
        else:
            self.move(self.cfg.get("pos_x", 60), self.cfg.get("pos_y", 60))
        self._update_menu_state()
        self.relayout()
        if not docked:
            self.ensure_visible_position()

    def _dock_area(self):
        """The work area of the screen the floating card was on."""
        anchor = QPoint(int(self.cfg.get("pos_x", 60)) + PANEL_W // 2,
                        int(self.cfg.get("pos_y", 60)) + 20)
        screen = QApplication.screenAt(anchor) or QApplication.primaryScreen()
        return screen.availableGeometry()

    def _apply_dock_geometry(self):
        area = self._dock_area()
        height = max(self.panel.height(), DOCK_TAB_H)
        top = self.cfg.get("dock_y")
        if not isinstance(top, int):
            top = area.top() + 60
        top = max(area.top(), min(top, area.bottom() - height + 1))
        self._dock_top = top
        tab_y = max(0, min(DOCK_TAB_Y, height - DOCK_TAB_H))
        shown = round(PANEL_W * self._reveal)
        right = self.cfg.get("view_mode") == "dock_right"

        if shown == 0:
            # Tucked away: the window is just the tab, so nothing invisible
            # sits on the screen edge catching clicks.
            self.tab.move(0, 0)
            x = area.right() + 1 - DOCK_TAB_W if right else area.left()
            self.setGeometry(x, top + tab_y, DOCK_TAB_W, DOCK_TAB_H)
            return

        # The window grows from the edge while the card stays pinned to its
        # inner side, so the card slides in rather than being uncovered.
        width = DOCK_TAB_W + shown
        if right:
            x = area.right() + 1 - width
            self.tab.move(0, tab_y)
            self.panel.move(DOCK_TAB_W, 0)
        else:
            x = area.left()
            self.tab.move(width - DOCK_TAB_W, tab_y)
            self.panel.move(width - DOCK_TAB_W - PANEL_W, 0)
        self.setGeometry(x, top, width, height)

    def toggle_dock(self):
        if not self._docked():
            return
        self._reveal_target = 0.0 if self._reveal_target > 0.5 else 1.0
        self.tab.expanded = self._reveal_target > 0.5
        self.tab.update()
        self._dock_anim.stop()
        self._dock_anim.setStartValue(float(self._reveal))
        self._dock_anim.setEndValue(float(self._reveal_target))
        self._dock_anim.start()
        if self._reveal_target:
            self.raise_()

    def _set_reveal(self, value):
        self._reveal = float(value)
        self._apply_dock_geometry()

    def _drag_dock(self, dy):
        self.cfg["dock_y"] = self._dock_top + dy
        self._apply_dock_geometry()
        self.cfg["dock_y"] = self._dock_top   # keep the clamped value

    # ---- Tray -------------------------------------------------------------

    def _build_tray(self):
        icon = self._make_icon()
        self.tray = QSystemTrayIcon(icon, self)
        self.tray.setToolTip("Claude & Codex Usage Widget")

        menu = QMenu()
        refresh_action = QAction("Refresh now", self)
        refresh_action.triggered.connect(lambda: self.fetch_usage(manual=True))
        menu.addAction(refresh_action)

        menu.addSeparator()

        self.service_actions = {}
        for name, label in (("claude", "Enable Claude"), ("codex", "Enable Codex")):
            action = QAction(label, self)
            action.setCheckable(True)
            action.toggled.connect(
                lambda checked, n=name: self.set_service_enabled(n, checked))
            menu.addAction(action)
            self.service_actions[name] = action

        menu.addSeparator()

        view_menu = menu.addMenu("View")
        view_group = QActionGroup(self)
        self.view_actions = {}
        for mode, label in (("floating", "Floating"),
                            ("dock_left", "Docked to left edge"),
                            ("dock_right", "Docked to right edge")):
            action = QAction(label, self)
            action.setCheckable(True)
            action.triggered.connect(lambda _checked, m=mode: self.set_view_mode(m))
            view_group.addAction(action)
            view_menu.addAction(action)
            self.view_actions[mode] = action

        self.hide_action = QAction("Hide widget", self)
        self.hide_action.triggered.connect(self.toggle_visibility)
        menu.addAction(self.hide_action)

        reset_action = QAction("Reset widget position", self)
        reset_action.triggered.connect(self.reset_widget_position)
        menu.addAction(reset_action)

        menu.addSeparator()

        settings_action = QAction("Settings...", self)
        settings_action.triggered.connect(self.open_settings)
        menu.addAction(settings_action)

        raw_action = QAction("Show last API response...", self)
        raw_action.triggered.connect(self.show_raw)
        menu.addAction(raw_action)

        menu.addSeparator()

        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(QApplication.instance().quit)
        menu.addAction(quit_action)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._tray_activated)
        self.tray.show()

    def _update_menu_state(self):
        """Sync the menu's check marks with the config."""
        for name, action in getattr(self, "service_actions", {}).items():
            action.blockSignals(True)
            action.setChecked(bool(self.cfg.get(f"{name}_enabled", True)))
            action.blockSignals(False)
        action = getattr(self, "view_actions", {}).get(self.cfg.get("view_mode"))
        if action:
            action.setChecked(True)

    def _make_icon(self):
        pix = QPixmap(32, 32)
        pix.fill(Qt.transparent)
        p = QPainter(pix)
        p.setRenderHint(QPainter.Antialiasing)
        p.setBrush(QColor(214, 100, 60))
        p.setPen(Qt.NoPen)
        p.drawEllipse(2, 2, 28, 28)
        p.setPen(QColor(255, 255, 255))
        f = QFont()
        f.setBold(True)
        f.setPointSize(14)
        p.setFont(f)
        p.drawText(pix.rect(), Qt.AlignCenter, "C")
        p.end()
        return QIcon(pix)

    def _tray_activated(self, reason):
        if reason == QSystemTrayIcon.Trigger:
            self.toggle_visibility()

    def toggle_visibility(self):
        if self.isVisible() and not self.isMinimized():
            self.setVisible(False)
            self.refresh_timer.stop()
            self.hide_action.setText("Show widget")
        else:
            self.show_widget()

    def show_widget(self):
        self.relayout()
        self.ensure_visible_position()
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.hide_action.setText("Hide widget")
        self._apply_refresh_interval()
        self.fetch_usage()

    def reset_widget_position(self):
        if self._docked():
            self.cfg["view_mode"] = "floating"
            self._apply_view_mode()
        screen = QApplication.primaryScreen()
        if screen:
            self.move(screen.availableGeometry().topLeft() + QPoint(60, 60))
        self.show_widget()
        self._save_position()

    def _watch_screen(self, screen):
        screen.availableGeometryChanged.connect(self.ensure_visible_position)
        QTimer.singleShot(0, self.ensure_visible_position)

    def ensure_visible_position(self):
        if self._docked():
            self._apply_dock_geometry()
            return
        screens = QApplication.screens()
        if not screens:
            return
        position = visible_widget_position(
            self.frameGeometry(), [screen.availableGeometry() for screen in screens],
            QApplication.primaryScreen().availableGeometry(),
        )
        if position != self.pos():
            self.move(position)
            self._save_position()

    def _save_position(self):
        # pos_x/pos_y is the floating card's position: the docked window's
        # position is derived, so it must not overwrite it.
        if not self._docked():
            self.cfg["pos_x"] = self.x()
            self.cfg["pos_y"] = self.y()
        save_config(self.cfg)

    def showEvent(self, event):
        super().showEvent(event)
        self.ensure_visible_position()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Usage rows can grow after the first refresh near a screen edge.
        if not self._docked():
            QTimer.singleShot(0, self.ensure_visible_position)

    # ---- Dragging -----------------------------------------------------

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and not self._docked():
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event):
        if self._drag_pos is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, event):
        if self._drag_pos is not None:
            self._drag_pos = None
            self._save_position()

    def contextMenuEvent(self, event):
        self.tray.contextMenu().exec(event.globalPos())

    # ---- Fetch / render -------------------------------------------------

    def _apply_refresh_interval(self):
        secs = max(15, int(self.cfg.get("refresh_seconds", 60)))
        self.refresh_timer.start(secs * 1000)

    def fetch_usage(self, manual=False):
        """Refresh every enabled service. ``manual`` (Refresh now, saving
        Settings) also resumes a service paused for sign-in or setup."""
        for name in ("claude", "codex"):
            if self.cfg.get(f"{name}_enabled", True):
                self._fetch_service(name, manual)

    def _fetch_service(self, name, manual=False):
        if name == "claude":
            self.claude_section.fetch(UsageFetcher(
                self.cfg.get("credentials_path", DEFAULT_CREDENTIALS_PATH),
            ), manual)
        else:
            self.codex_section.fetch(
                CodexUsageFetcher(self.cfg.get("codex_executable", "")), manual)

    def _retick(self):
        self.claude_section.retick()
        self.codex_section.retick()

    def show_raw(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Last raw API response")
        dlg.resize(600, 500)
        layout = QVBoxLayout(dlg)
        text = QPlainTextEdit()
        text.setReadOnly(True)
        text.setPlainText(
            "Claude\n" + (self.claude_section.last_raw or "(no data yet)")
            + "\n\nCodex\n" + (self.codex_section.last_raw or "(no data yet)")
        )
        layout.addWidget(text)
        dlg.exec()

    # ---- Settings ---------------------------------------------------------

    def open_settings(self):
        dlg = SettingsDialog(dict(self.cfg), self)
        if dlg.exec() == QDialog.Accepted:
            new_cfg = dlg.apply_to_config()
            self.cfg.update(new_cfg)
            save_config(self.cfg)
            set_start_at_login(self.cfg.get("start_at_login", False))
            self._apply_refresh_interval()
            self.fetch_usage(manual=True)

    def closeEvent(self, event):
        self._save_position()
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    widget = UsageWidget()
    widget.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
