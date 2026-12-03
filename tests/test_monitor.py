import datetime as dt
import unittest
from unittest.mock import patch

import monitor
from monitor import MARKETS, build_metrics, find_signals, format_message


class MonitorTests(unittest.TestCase):
    def test_drawdown_crosses_first_and_second_stage(self):
        rows = [(dt.date(2025, 1, 1) + dt.timedelta(days=i), 100.0) for i in range(252)]
        rows += [
            (dt.date(2025, 10, 1), 95.0),
            (dt.date(2025, 10, 2), 89.0),
            (dt.date(2025, 10, 3), 84.0),
        ]
        metrics = build_metrics(rows)
        self.assertEqual(find_signals(metrics[:-1]), [("第一档", 3000)])
        self.assertEqual(find_signals(metrics), [("第二档", 5000)])

    def test_new_high_allows_next_cycle(self):
        rows = [(dt.date(2025, 1, 1) + dt.timedelta(days=i), 100.0) for i in range(252)]
        rows += [
            (dt.date(2025, 10, 1), 89.0),
            (dt.date(2025, 10, 2), 105.0),
            (dt.date(2025, 10, 3), 94.0),
        ]
        metrics = build_metrics(rows)
        self.assertEqual(find_signals(metrics), [("第一档", 3000)])

    def test_sp500_message_is_distinguishable(self):
        current = build_metrics(
            [(dt.date(2025, 1, 1) + dt.timedelta(days=i), 100.0) for i in range(255)]
        )[-1]
        self.assertIsNotNone(current)
        message = format_message(current, [("第一档", 3000)], MARKETS["sp500"])
        self.assertIn("SP500 标普500加仓提醒", message)

    def test_fetch_market_falls_back_to_tencent_when_cnbc_fails(self):
        fake_rows = [
            (dt.date(2025, 1, 1) + dt.timedelta(days=i), 20000.0 + i)
            for i in range(260)
        ]
        with patch(
            "monitor._fetch_cnbc_bars",
            side_effect=RuntimeError("CNBC error"),
        ), patch("monitor._fetch_tencent_kline", return_value=fake_rows) as tencent:
            rows = monitor.fetch_market(MARKETS["ndx"])
        tencent.assert_called_once_with(MARKETS["ndx"])
        self.assertEqual(len(rows), 260)

    def test_fetch_market_falls_back_to_fred_when_primary_sources_fail(self):
        fake_rows = [
            (dt.date(2025, 1, 1) + dt.timedelta(days=i), 20000.0 + i)
            for i in range(260)
        ]
        with patch(
            "monitor._fetch_cnbc_bars",
            side_effect=RuntimeError("CNBC error"),
        ), patch(
            "monitor._fetch_tencent_kline",
            side_effect=RuntimeError("Tencent error"),
        ), patch("monitor._fetch_fred_csv", return_value=fake_rows) as fred:
            rows = monitor.fetch_market(MARKETS["ndx"])
        fred.assert_called_once_with(MARKETS["ndx"])
        self.assertEqual(len(rows), 260)

    def test_oscillation_in_same_cycle_does_not_retrigger(self):
        rows = [(dt.date(2025, 1, 1) + dt.timedelta(days=i), 100.0) for i in range(252)]
        rows += [
            (dt.date(2025, 10, 1), 89.0),
            (dt.date(2025, 10, 2), 92.0),
            (dt.date(2025, 10, 3), 89.5),
        ]
        metrics = build_metrics(rows)
        self.assertEqual(find_signals(metrics), [])

    def test_fetch_market_deduplicates_and_sorts(self):
        unordered = [
            (dt.date(2025, 1, 1) + dt.timedelta(days=i), 100.0 + i)
            for i in range(260, 0, -1)
        ] + [(dt.date(2025, 1, 2), 999.0)]
        with patch("monitor._fetch_yahoo_chart", return_value=unordered):
            rows = monitor.fetch_market(MARKETS["ndx"])
        self.assertEqual(len(rows), 260)
        self.assertEqual(rows[0][0], dt.date(2025, 1, 2))
        self.assertLess(rows[0][0], rows[-1][0])

    def test_format_message_includes_vix_rsi_ma200(self):
        rows = [(dt.date(2025, 1, 1) + dt.timedelta(days=i), 100.0 + (i % 3)) for i in range(255)]
        current = build_metrics(rows)[-1]
        self.assertIsNotNone(current)
        self.assertIsNotNone(current.ma200)
        self.assertIsNotNone(current.rsi14)
        msg = format_message(
            current,
            [("第一档", 3000)],
            MARKETS["ndx"],
            vix_latest=(dt.date(2025, 9, 12), 26.5),
        )
        self.assertIn("MA60：", msg)
        self.assertIn("MA200：", msg)
        self.assertIn("RSI(14)：", msg)
        self.assertIn("VIX 恐慌指数：26.50", msg)

    def test_write_snapshot_creates_market_json(self):
        import json
        import tempfile
        from pathlib import Path

        rows = [(dt.date(2025, 1, 1) + dt.timedelta(days=i), 100.0) for i in range(255)]
        current = build_metrics(rows)[-1]
        self.assertIsNotNone(current)
        with tempfile.TemporaryDirectory() as tmp:
            out = monitor.write_snapshot(
                current,
                [("第一档", 3000)],
                MARKETS["ndx"],
                vix_latest=(dt.date(2025, 9, 12), 21.5),
                snapshot_dir=tmp,
            )
            self.assertTrue(Path(out).exists())
            data = json.loads(Path(out).read_text(encoding="utf-8"))
            self.assertEqual(data["market"], "ndx")
            self.assertEqual(data["vix"], 21.5)
            self.assertEqual(data["signals"], ["第一档"])


if __name__ == "__main__":
    unittest.main()
