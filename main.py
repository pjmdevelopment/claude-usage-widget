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
See codex_usage.py. Each provider refreshes independently.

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
from PySide6.QtCore import Qt, QTimer, Signal, QObject, QPoint
from PySide6.QtGui import QPainter, QColor, QFont, QAction, QIcon, QPixmap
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
        result = {"ok": False, "error": "", "limits": [], "plan": "", "raw": ""}
        try:
            data = read_codex_usage(self.executable)
            result["raw"] = json.dumps(data, indent=2)[:8000]
            result["limits"], result["plan"] = parse_codex_limits(data)
            result["ok"] = True
            if not result["limits"]:
                result["error"] = "No subscription limits reported — use a ChatGPT login in Codex"
        except CodexUsageError as error:
            result["error"] = str(error)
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

    def fetch(self, fetcher):
        if self.fetching:
            return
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
            self.status_label.setText(error)
            if result.get("retry_after"):
                self.cooldown_until = time.monotonic() + result["retry_after"]
        # Let Qt process visibility/word-wrap changes before shrinking/growing.
        QTimer.singleShot(0, self.window().adjustSize)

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


class UsageWidget(QWidget):
    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        self._drag_pos = None

        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFixedWidth(280)
        self.move(self.cfg.get("pos_x", 60), self.cfg.get("pos_y", 60))

        self._build_ui()
        self._build_tray()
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
        self.root = QVBoxLayout(self)
        self.root.setContentsMargins(16, 14, 16, 14)
        self.root.setSpacing(10)

        self.claude_section = UsageSection("Claude", self)
        self.root.addWidget(self.claude_section)
        divider = QWidget()
        divider.setFixedHeight(1)
        divider.setStyleSheet("background: rgba(255, 255, 255, 30);")
        self.root.addWidget(divider)
        self.codex_section = UsageSection("Codex", self)
        self.root.addWidget(self.codex_section)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setBrush(QColor(24, 24, 24, 230))
        painter.setPen(QColor(255, 255, 255, 30))
        painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 14, 14)

    # ---- Tray -------------------------------------------------------------

    def _build_tray(self):
        icon = self._make_icon()
        self.tray = QSystemTrayIcon(icon, self)
        self.tray.setToolTip("Claude & Codex Usage Widget")

        menu = QMenu()
        refresh_action = QAction("Refresh now", self)
        refresh_action.triggered.connect(self.fetch_usage)
        menu.addAction(refresh_action)

        menu.addSeparator()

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
        self.adjustSize()
        self.ensure_visible_position()
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.hide_action.setText("Hide widget")
        self._apply_refresh_interval()
        self.fetch_usage()

    def reset_widget_position(self):
        screen = QApplication.primaryScreen()
        if screen:
            self.move(screen.availableGeometry().topLeft() + QPoint(60, 60))
        self.show_widget()
        self._save_position()

    def _watch_screen(self, screen):
        screen.availableGeometryChanged.connect(self.ensure_visible_position)
        QTimer.singleShot(0, self.ensure_visible_position)

    def ensure_visible_position(self):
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
        self.cfg["pos_x"] = self.x()
        self.cfg["pos_y"] = self.y()
        save_config(self.cfg)

    def showEvent(self, event):
        super().showEvent(event)
        self.ensure_visible_position()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Usage rows can grow after the first refresh near a screen edge.
        QTimer.singleShot(0, self.ensure_visible_position)

    # ---- Dragging -----------------------------------------------------

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event):
        if self._drag_pos is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, event):
        self._drag_pos = None
        self._save_position()

    def contextMenuEvent(self, event):
        self.tray.contextMenu().exec(event.globalPos())

    # ---- Fetch / render -------------------------------------------------

    def _apply_refresh_interval(self):
        secs = max(15, int(self.cfg.get("refresh_seconds", 60)))
        self.refresh_timer.start(secs * 1000)

    def fetch_usage(self):
        self.claude_section.fetch(UsageFetcher(
            self.cfg.get("credentials_path", DEFAULT_CREDENTIALS_PATH),
        ))
        self.codex_section.fetch(CodexUsageFetcher(self.cfg.get("codex_executable", "")))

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
            self.fetch_usage()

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
