import contextlib
import datetime as dt
import io
import os
import unittest
from unittest.mock import patch

import requests
import monitor


class NotificationTests(unittest.TestCase):
    def response(self, status):
        response = requests.Response()
        response.status_code = status
        response.url = "https://api.telegram.org/botSECRET/sendMessage"
        response._content = b'{"ok": true}'
        return response

    def test_telegram_recovers_from_502(self):
        with patch.dict(os.environ, TELEGRAM_BOT_TOKEN="SECRET", TELEGRAM_CHAT_ID="123"):
            with patch("monitor.requests.post", side_effect=[
                self.response(502), self.response(200)
            ]) as post, patch("time.sleep"):
                monitor.send_telegram("hello")
        self.assertEqual(post.call_count, 2)

    def test_telegram_failure_is_bounded_and_redacted(self):
        with patch.dict(os.environ, TELEGRAM_BOT_TOKEN="SECRET", TELEGRAM_CHAT_ID="123"):
            with patch("monitor.requests.post", return_value=self.response(502)) as post, patch("time.sleep"):
                with self.assertRaises(RuntimeError) as raised:
                    monitor.send_telegram("hello")
        self.assertEqual(post.call_count, 3)
        self.assertNotIn("SECRET", str(raised.exception))

    def test_permanent_telegram_error_is_not_retried(self):
        with patch.dict(os.environ, TELEGRAM_BOT_TOKEN="SECRET", TELEGRAM_CHAT_ID="123"):
            with patch("monitor.requests.post", return_value=self.response(401)) as post:
                with self.assertRaises(RuntimeError):
                    monitor.send_telegram("hello")
        self.assertEqual(post.call_count, 1)

    def test_email_is_attempted_when_telegram_fails(self):
        for test_mode in ("true", ""):
            with self.subTest(test_mode=test_mode), patch.dict(
                os.environ, MARKET="ndx", TEST_NOTIFICATION=test_mode
            ), patch("monitor.fetch_market", return_value=[]), patch(
                "monitor.build_metrics", return_value=[
                    monitor.DailyMetric(dt.date(2026, 11, 2), 89, 100, .11, 95, False)
                ]
            ), patch("monitor.find_signals", return_value=[("第一档", 3000)]), patch(
                "monitor.send_telegram", side_effect=RuntimeError("Telegram unavailable")
            ), patch("monitor.send_email") as email, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                result = monitor.main()
                self.assertEqual(result, 1)
                email.assert_called_once()
