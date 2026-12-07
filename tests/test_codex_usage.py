import io
import json
import os
import threading
import unittest
import unittest.mock
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from codex_usage import CodexUsageError, parse_codex_limits, read_codex_usage
from PySide6.QtCore import QPoint, QRect
from PySide6.QtGui import QAction
from main import (
    QApplication, CodexUsageFetcher, UsageFetcher, UsageSection, UsageWidget,
    DEFAULT_CONFIG, CODEX_RATE_LIMIT_BACKOFF, DOCK_TAB_W, PANEL_W,
    visible_widget_position,
)


def snapshot(percent=25, minutes=300):
    return {"primary": {"usedPercent": percent, "windowDurationMins": minutes,
                        "resetsAt": 2000000000}, "planType": "plus"}


class ParsingTests(unittest.TestCase):
    def test_session_and_weekly_windows(self):
        bucket = snapshot(0)
        bucket["secondary"] = {"usedPercent": 92, "windowDurationMins": 10080,
                               "resetsAt": 2000000000}
        rows, plan = parse_codex_limits({"rateLimits": bucket})
        self.assertEqual(plan, "Plus")
        self.assertEqual([r["label"] for r in rows], ["Current session (5h)", "Weekly limits"])
        self.assertEqual([r["percent"] for r in rows], [0, 92])
        self.assertEqual(rows[1]["severity"], "critical")
        self.assertEqual(rows[0]["resets_at"], "2033-05-18T03:33:20+00:00")

    def test_multiple_buckets_do_not_duplicate_legacy_snapshot(self):
        rows, _ = parse_codex_limits({
            "rateLimits": snapshot(),
            "rateLimitsByLimitId": {"spark": dict(snapshot(80, 60), limitName="Spark"),
                                   "codex": snapshot()},
        })
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["label"], "Current session (5h)")
        self.assertEqual(rows[1]["label"], "Spark · 1-hour limit")
        self.assertEqual(rows[1]["severity"], "warning")

    def test_missing_and_invalid_data_is_not_zero_usage(self):
        for data in ({}, {"rateLimits": None}, {"rateLimits": {"primary": None}},
                     {"rateLimits": snapshot(float("nan"))},
                     {"rateLimits": snapshot("25")}, {"rateLimits": snapshot(True)}):
            with self.subTest(data=data):
                self.assertEqual(parse_codex_limits(data)[0], [])

    def test_unusual_window_and_invalid_reset(self):
        bucket = snapshot(120, 15)
        bucket["primary"]["resetsAt"] = 10 ** 100
        rows, _ = parse_codex_limits({"rateLimits": bucket})
        self.assertEqual(rows[0]["label"], "15-minute limit")
        self.assertEqual(rows[0]["percent"], 100)
        self.assertIsNone(rows[0]["resets_at"])

    def test_claude_parser_preserved(self):
        rows = UsageFetcher._parse_limits({
            "five_hour": {"utilization": 12}, "seven_day": {"utilization": 34},
        })
        self.assertEqual([r["percent"] for r in rows], [12, 34])


class CreditTests(unittest.TestCase):
    def parse(self, credits):
        return UsageFetcher._parse_limits({
            "limits": [{"kind": "session", "group": "session", "percent": 10}],
            "usage_credits": credits,
        })

    def test_unused_credits_are_hidden(self):
        for credits in ({"used": 0, "total": 5000, "unit": "usd_cents"}, {"percent": 0}):
            with self.subTest(credits=credits):
                self.assertEqual([r["label"] for r in self.parse(credits)], ["Current session"])

    def test_spent_credits_are_shown(self):
        rows = self.parse({"used": 250, "total": 5000, "unit": "usd_cents"})
        self.assertEqual(rows[-1]["label"], "Usage credits")
        self.assertEqual(rows[-1]["pct_text"], "$2.50 of $50.00")


class CodexFetcherTests(unittest.TestCase):
    def run_fetcher(self, error):
        fetcher = CodexUsageFetcher()
        results = []
        fetcher.finished.connect(results.append)
        with patch("main.read_codex_usage", side_effect=error):
            fetcher.run()
        return results[0]

    def test_sign_in_and_missing_codex_pause_auto_refresh(self):
        for kind in ("auth", "missing"):
            with self.subTest(kind=kind):
                result = self.run_fetcher(CodexUsageError("x", kind))
                self.assertTrue(result["paused"])
                self.assertIsNone(result["retry_after"])

    def test_rate_limit_backs_off(self):
        result = self.run_fetcher(CodexUsageError("x", "rate_limit"))
        self.assertFalse(result["paused"])
        self.assertEqual(result["retry_after"], CODEX_RATE_LIMIT_BACKOFF)

    def test_other_errors_keep_retrying(self):
        result = self.run_fetcher(CodexUsageError("timed out"))
        self.assertFalse(result["paused"])
        self.assertIsNone(result["retry_after"])


class CaptureInput(io.StringIO):
    def close(self):
        self.sent = self.getvalue()
        super().close()


class FakeProcess:
    def __init__(self, replies):
        self.stdin = CaptureInput()
        self.stdout = io.StringIO("\n".join(json.dumps(r) for r in replies) + "\n")
        self.stopped = False

    def poll(self):
        return 0 if self.stopped else None

    def terminate(self):
        self.stopped = True

    def wait(self, timeout=None):
        return 0


class ProtocolTests(unittest.TestCase):
    def run_reader(self, process, **kwargs):
        with patch("codex_usage.find_codex", return_value="codex"), \
             patch("codex_usage.subprocess.Popen", return_value=process):
            return read_codex_usage(**kwargs)

    def test_handshake_notifications_and_usage_read_only(self):
        data = {"rateLimits": snapshot()}
        process = FakeProcess([{"id": 1, "result": {}},
                               {"method": "account/updated", "params": {}},
                               {"id": 2, "result": data}])
        self.assertEqual(self.run_reader(process), data)
        sent = [json.loads(line) for line in process.stdin.sent.splitlines()]
        self.assertEqual([m["method"] for m in sent],
                         ["initialize", "initialized", "account/rateLimits/read"])
        self.assertTrue(process.stopped)
        self.assertTrue(process.stdout.closed)

    def test_auth_error_is_actionable_and_does_not_expose_server_details(self):
        process = FakeProcess([{"id": 1, "result": {}},
                               {"id": 2, "error": {"message": "401: private server details"}}])
        with self.assertRaisesRegex(CodexUsageError, "Sign in with your ChatGPT") as error:
            self.run_reader(process)
        self.assertNotIn("private", str(error.exception))
        self.assertTrue(process.stopped)

    def test_rate_limit_is_not_mistaken_for_auth(self):
        process = FakeProcess([{"id": 1, "result": {}},
                               {"id": 2, "error": {"message": "ChatGPT rate limit reached"}}])
        with self.assertRaises(CodexUsageError) as error:
            self.run_reader(process)
        self.assertEqual(error.exception.kind, "rate_limit")

    def test_early_exit(self):
        process = FakeProcess([])
        with self.assertRaisesRegex(CodexUsageError, "Codex exited"):
            self.run_reader(process)
        self.assertTrue(process.stdout.closed)

    def test_timeout_terminates_process(self):
        release = threading.Event()

        class BlockingOutput(io.StringIO):
            def __next__(self):
                release.wait(2)
                raise StopIteration

        process = FakeProcess([])
        process.stdout = BlockingOutput()
        original_terminate = process.terminate

        def terminate():
            original_terminate()
            release.set()

        process.terminate = terminate
        with self.assertRaisesRegex(CodexUsageError, "timed out"):
            self.run_reader(process, timeout=0.01)
        self.assertTrue(process.stopped)


class WindowPositionTests(unittest.TestCase):
    def test_saved_position_on_disconnected_monitor_recovers(self):
        screen = QRect(0, 30, 3072, 1698)
        self.assertEqual(visible_widget_position(QRect(4823, 194, 280, 397), [screen], screen),
                         QPoint(60, 90))

    def test_negative_secondary_monitor_position_is_preserved(self):
        primary = QRect(0, 0, 1920, 1040)
        secondary = QRect(-1920, -200, 1920, 1080)
        self.assertEqual(visible_widget_position(QRect(-1600, -100, 280, 397),
                                                [primary, secondary], primary),
                         QPoint(-1600, -100))

    def test_partial_window_is_clamped_above_taskbar(self):
        screen = QRect(0, 30, 1920, 1010)
        frame = QRect(1800, 900, 280, 397)
        position = visible_widget_position(frame, [screen], screen)
        frame.moveTopLeft(position)
        self.assertTrue(screen.contains(frame))

    def test_gaps_between_monitors_are_not_visible_desktop(self):
        primary = QRect(0, 0, 1920, 1080)
        secondary = QRect(2500, 0, 1920, 1080)
        self.assertEqual(visible_widget_position(QRect(2000, 100, 280, 397),
                                                [primary, secondary], primary), QPoint(60, 60))

    def test_oversized_widget_keeps_top_accessible(self):
        screen = QRect(0, 0, 800, 600)
        self.assertEqual(visible_widget_position(QRect(60, 500, 280, 1000), [screen], screen),
                         QPoint(60, 0))


class WidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        # Tests must never modify the user's saved position or other settings.
        saver = patch("main.save_config")
        self.save_config = saver.start()
        self.addCleanup(saver.stop)

    def test_show_recovers_hidden_offscreen_widget_and_reset_is_persisted(self):
        cfg = dict(DEFAULT_CONFIG, pos_x=4823, pos_y=194)
        with patch("main.load_config", return_value=cfg), \
             patch.object(UsageWidget, "_build_tray"), \
             patch.object(UsageWidget, "fetch_usage"):
            widget = UsageWidget()
            widget.hide_action = QAction("Show widget", widget)
            widget.toggle_visibility()
            self.app.processEvents()
            area = self.app.primaryScreen().availableGeometry()
            self.assertTrue(widget.isVisible())
            self.assertTrue(area.contains(widget.frameGeometry()))
            self.assertEqual(widget.hide_action.text(), "Hide widget")
            self.assertTrue(widget.refresh_timer.isActive())
            widget.toggle_visibility()
            self.assertFalse(widget.isVisible())
            self.assertFalse(widget.refresh_timer.isActive())
            widget.reset_widget_position()
            self.assertTrue(widget.isVisible())
            self.assertTrue(area.contains(widget.frameGeometry()))
            self.assertEqual(cfg["pos_x"], widget.x())
            self.save_config.assert_called()
        widget.refresh_timer.stop()
        widget.tick_timer.stop()
        widget.hide()
        widget.deleteLater()
        self.app.processEvents()

    def test_codex_below_claude_and_errors_preserve_other_provider(self):
        with patch("main.load_config", return_value=dict(DEFAULT_CONFIG)), \
             patch.object(UsageWidget, "_build_tray"), \
             patch.object(UsageWidget, "fetch_usage"):
            widget = UsageWidget()
        widget.show()
        rows, plan = parse_codex_limits({"rateLimits": snapshot()})
        success = {"ok": True, "limits": rows, "plan": plan, "raw": "{}"}
        widget.claude_section.on_result(success)
        widget.codex_section.on_result(success)
        self.app.processEvents()
        self.assertGreater(widget.codex_section.y(), widget.claude_section.y())
        widget.claude_section.on_result({"ok": False, "error": "Rate limited", "retry_after": 60})
        self.assertEqual(widget.codex_section.status_label.text()[:7], "Updated")
        self.assertEqual(widget.claude_section.rows[0].pct.text(), "25% used")
        self.assertIn("Showing data from", widget.claude_section.status_label.text())
        self.assertEqual(widget.codex_section.cooldown_until, 0)
        widget.refresh_timer.stop()
        widget.tick_timer.stop()
        widget.hide()
        widget.deleteLater()
        self.app.processEvents()

    def test_success_with_no_limits_clears_old_rows(self):
        section = UsageSection("Codex")
        rows, _ = parse_codex_limits({"rateLimits": snapshot()})
        section.on_result({"ok": True, "limits": rows})
        section.on_result({"ok": True, "limits": [], "error": "No subscription limits reported"})
        self.assertTrue(section.rows[0].isHidden())
        self.assertIn("No subscription limits", section.status_label.text())
        self.app.processEvents()
        section.deleteLater()
        self.app.processEvents()

    def test_paused_section_skips_timed_refresh_until_manual(self):
        section = UsageSection("Codex")
        section.on_result({"ok": False, "error": "Sign in", "paused": True})
        self.assertIn("Paused", section.status_label.text())
        fetcher = unittest.mock.MagicMock()
        with patch("main.threading.Thread") as thread:
            section.fetch(fetcher)
            thread.assert_not_called()
            section.fetch(fetcher, manual=True)
            thread.assert_called_once()
        self.assertFalse(section.paused)
        self.app.processEvents()
        section.deleteLater()
        self.app.processEvents()

    def make_widget(self, **cfg):
        config = dict(DEFAULT_CONFIG, **cfg)
        with patch("main.load_config", return_value=config),              patch.object(UsageWidget, "_build_tray"),              patch.object(UsageWidget, "fetch_usage"):
            widget = UsageWidget()
        widget.hide_action = QAction("Hide widget", widget)
        self.addCleanup(self.dispose, widget)
        return widget, config

    def dispose(self, widget):
        widget.refresh_timer.stop()
        widget.tick_timer.stop()
        widget.hide()
        widget.deleteLater()
        self.app.processEvents()

    def test_disabled_service_is_hidden_and_not_fetched(self):
        widget, _ = self.make_widget(codex_enabled=False)
        widget.show()
        self.app.processEvents()
        self.assertTrue(widget.codex_section.isHidden())
        self.assertTrue(widget.divider.isHidden())
        with patch.object(widget.claude_section, "fetch") as claude,              patch.object(widget.codex_section, "fetch") as codex:
            widget.fetch_usage()
        claude.assert_called_once()
        codex.assert_not_called()
        widget.set_service_enabled("claude", False)
        self.app.processEvents()
        self.assertFalse(widget.empty_label.isHidden())

    def test_dock_tucks_to_edge_and_slides_out(self):
        widget, config = self.make_widget(pos_x=200, pos_y=150)
        widget.show()
        self.app.processEvents()
        area = self.app.primaryScreen().availableGeometry()
        widget.set_view_mode("dock_right")
        self.assertEqual(config["dock_y"], 150)
        self.assertEqual(widget.width(), DOCK_TAB_W)
        self.assertEqual(widget.geometry().right(), area.right())
        widget._set_reveal(1.0)
        self.assertEqual(widget.width(), DOCK_TAB_W + PANEL_W)
        self.assertEqual(widget.geometry().right(), area.right())
        self.assertEqual(widget.panel.geometry().right(), widget.width() - 1)
        # The floating position is kept for when the dock is turned off.
        widget._save_position()
        self.assertEqual((config["pos_x"], config["pos_y"]), (200, 150))
        widget.set_view_mode("dock_left")
        self.assertEqual(widget.x(), area.left())
        widget.set_view_mode("floating")
        self.assertEqual(widget.pos(), QPoint(200, 150))
        self.assertEqual(widget.width(), PANEL_W)


if __name__ == "__main__":
    unittest.main()
