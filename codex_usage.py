"""Read subscription limits via Codex's documented local app-server protocol.

No prompts are sent and no conversation is created. Codex manages its own login.
Protocol: https://learn.chatgpt.com/docs/app-server#6-rate-limits-chatgpt
"""

import glob
import json
import math
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone


class CodexUsageError(Exception):
    """An actionable error safe to show in the widget.

    ``kind`` tells the widget how to react: "auth" and "missing" need the user
    to act, so auto-refresh pauses; "rate_limit" backs off; anything else
    ("error") retries on the normal schedule."""

    def __init__(self, message, kind="error"):
        super().__init__(message)
        self.kind = kind


def find_codex(executable=""):
    if executable:
        path = os.path.expanduser(os.path.expandvars(executable))
        found = shutil.which(path)
        if found:
            return found
        raise CodexUsageError("Codex executable not found — check Settings", "missing")

    found = shutil.which("codex")
    if found:
        return found
    # Desktop launches may not inherit a terminal's PATH. Also support the
    # native executable bundled with the official VS Code extension.
    home = os.path.expanduser("~")
    candidates = [
        os.path.join(home, ".local", "bin", "codex"),
        "/opt/homebrew/bin/codex", "/usr/local/bin/codex",
        "/Applications/Codex.app/Contents/Resources/codex",
    ]
    binary = "codex.exe" if sys.platform.startswith("win") else "codex"
    for editor in (".vscode", ".vscode-insiders"):
        candidates.extend(sorted(glob.glob(os.path.join(
            home, editor, "extensions", "openai.chatgpt-*", "bin", "*", binary,
        )), key=os.path.getmtime, reverse=True))
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    raise CodexUsageError("Install Codex or set its executable in Settings", "missing")


def read_codex_usage(executable="", timeout=25):
    """Perform the handshake and read limits, with a deadline and cleanup."""
    command = [find_codex(executable), "app-server"]
    options = {}
    if sys.platform.startswith("win"):
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
            cwd=tempfile.gettempdir(), **options,
        )
    except OSError:
        raise CodexUsageError("Couldn't start Codex — check its executable in Settings", "missing") from None

    messages = queue.Queue()

    def receive():
        try:
            for line in process.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    messages.put(message)
        finally:
            messages.put(None)

    reader = threading.Thread(target=receive, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout

    def send(message):
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()

    def request(request_id, method, params=None):
        message = {"id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        send(message)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CodexUsageError("Codex timed out — try Refresh now")
            try:
                reply = messages.get(timeout=remaining)
            except queue.Empty:
                raise CodexUsageError("Codex timed out — try Refresh now") from None
            if reply is None:
                raise CodexUsageError("Codex exited — check its installation and configuration")
            if reply.get("id") != request_id:
                continue
            if "error" in reply:
                # Do not expose arbitrary subprocess diagnostics or account data.
                error = reply["error"]
                detail = str(error.get("message", "") if isinstance(error, dict) else "").lower()
                # Rate limits first: their messages can also mention ChatGPT.
                if any(term in detail for term in ("429", "rate limit", "too many requests")):
                    raise CodexUsageError("Codex is rate limited — backing off", "rate_limit")
                if any(term in detail for term in ("401", "unauthorized", "not logged", "not authenticated", "chatgpt", "auth")):
                    raise CodexUsageError("Sign in with your ChatGPT account in Codex, then refresh", "auth")
                raise CodexUsageError("Couldn't read Codex limits — check your connection and Codex login")
            result = reply.get("result")
            if not isinstance(result, dict):
                raise CodexUsageError("Unexpected Codex response — update Codex and retry")
            return result

    try:
        request(1, "initialize", {"clientInfo": {
            "name": "claude_codex_usage_widget", "title": "Claude & Codex Usage Widget",
            "version": "1.0.0",
        }})
        send({"method": "initialized"})
        return request(2, "account/rateLimits/read")
    except (OSError, ValueError):
        raise CodexUsageError("Couldn't communicate with Codex — try Refresh now") from None
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        reader.join(timeout=1)
        process.stdin.close()
        process.stdout.close()


def parse_codex_limits(data):
    """Normalize single/multiple quota buckets to the widget's usage rows."""
    buckets = data.get("rateLimitsByLimitId")
    if not isinstance(buckets, dict) or not buckets:
        snapshot = data.get("rateLimits")
        buckets = {"codex": snapshot} if isinstance(snapshot, dict) else {}
    rows = []
    plan = ""
    for bucket_id, bucket in sorted(buckets.items(), key=lambda item: item[0] != "codex"):
        if not isinstance(bucket, dict):
            continue
        plan = plan or str(bucket.get("planType") or "")
        prefix = "" if bucket_id == "codex" else str(bucket.get("limitName") or bucket_id) + " · "
        for key in ("primary", "secondary"):
            window = bucket.get(key)
            if not isinstance(window, dict):
                continue
            percent = window.get("usedPercent")
            if isinstance(percent, bool) or not isinstance(percent, (int, float)) or not math.isfinite(percent):
                continue
            minutes = window.get("windowDurationMins")
            if minutes == 300:
                label = "Current session (5h)"
            elif minutes == 10080:
                label = "Weekly limits"
            elif isinstance(minutes, (int, float)) and minutes > 0:
                label = f"{minutes / 60:g}-hour limit" if minutes % 60 == 0 else f"{minutes:g}-minute limit"
            else:
                label = "Primary limit" if key == "primary" else "Secondary limit"
            resets_at = None
            timestamp = window.get("resetsAt")
            if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
                try:
                    resets_at = datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
                except (ValueError, OverflowError, OSError):
                    pass
            rows.append({
                "label": prefix + label,
                "percent": max(0, min(100, percent)),
                "severity": "critical" if percent >= 90 else "warning" if percent >= 75 else "normal",
                "resets_at": resets_at,
            })
    return rows, plan.replace("_", " ").title()
