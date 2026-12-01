import contextlib
import datetime as dt
import io
import os
import unittest
from unittest.mock import patch

import monitor


class NotificationTests(unittest.TestCase):
    def test_test_and_signal_notifications_use_only_email(self):
        for test_mode in ("true", ""):
            with self.subTest(test_mode=test_mode), patch.dict(
                os.environ, MARKET="ndx", TEST_NOTIFICATION=test_mode,
                TELEGRAM_BOT_TOKEN="unused", TELEGRAM_CHAT_ID="unused"
            ), patch("monitor.fetch_market", return_value=[]), patch(
                "monitor.fetch_vix", return_value=(dt.date(2026, 11, 2), 22.5)
            ), patch(
                "monitor.build_metrics", return_value=[
                    monitor.DailyMetric(dt.date(2026, 11, 2), 89, 100, .11, 95, False)
                ]
            ), patch("monitor.find_signals", return_value=[("第一档", 3000)]), patch(
                "monitor.requests.post", side_effect=AssertionError("Unexpected HTTP notification")
            ), patch("monitor.send_email") as email, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(monitor.main(), 0)
                email.assert_called_once()
                self.assertNotIn("Telegram", email.call_args.args[0])

    def test_email_failure_keeps_workflow_failed(self):
        with patch.dict(os.environ, MARKET="ndx", TEST_NOTIFICATION="true"), patch(
            "monitor.send_email", side_effect=RuntimeError("SMTP unavailable")
        ), contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(monitor.main(), 1)
        self.assertIn("SMTP unavailable", errors.getvalue())
