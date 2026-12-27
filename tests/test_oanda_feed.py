import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from live_data import refresh
from oanda_feed import _decode, fetch_market
from wickless_bot import INSTRUMENTS, load_bars, load_current_quote


class OandaTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 22, 10, 1, tzinfo=timezone.utc)
        self.env = patch.dict(os.environ, {
            "WICKLESS_DATA_FEED": "oanda", "OANDA_ENVIRONMENT": "practice",
            "OANDA_ACCOUNT_ID": "001-123-45", "OANDA_API_TOKEN": "fixture",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.candles = {
            "instrument": "EUR_USD", "granularity": "M15",
            "candles": [
                {"time": f"2026-12-22T{clock}:00.000000000Z", "complete": complete,
                 "bid": dict.fromkeys("ohlc", "1.0520"),
                 "ask": dict.fromkeys("ohlc", "1.0521")}
                for clock, complete in [("09:45", True), ("10:00", False)]
            ],
        }
        self.prices = {"prices": [{
            "instrument": "EUR_USD", "time": "2026-12-22T10:00:59.500000000Z",
            "tradeable": True, "bids": [{"price": "1.0522"}], "asks": [{"price": "1.0523"}],
        }]}

    @patch("oanda_feed.http.client.HTTPSConnection")
    def test_only_pricing_gets_and_current_quote_is_separate_from_close(self, connect):
        conn = connect.return_value
        conn.getresponse.side_effect = [
            Mock(status=200, read=Mock(return_value=json.dumps(body).encode()))
            for body in [self.candles, self.prices]
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ready = refresh(root, instruments=["eurusd"], now=self.now)
            bars = load_bars(ready["eurusd"], keep_flat=True)
            quote = load_current_quote(root / "eurusd-quote-live.json", instrument="eurusd")
            self.assertEqual(len([b for b in bars if b.close_time <= self.now]), 1)
            self.assertEqual(bars[0].close, 1.0520)
            self.assertEqual(quote.bid, 1.0522)
            self.assertEqual(quote.ask, 1.0523)
        self.assertEqual(connect.call_args.args[0], "api-fxpractice.oanda.com")
        calls = conn.request.call_args_list
        self.assertEqual([call.args[0] for call in calls], ["GET", "GET"])
        self.assertIn("/instruments/EUR_USD/candles?price=BA", calls[0].args[1])
        self.assertIn("/pricing?instruments=EUR_USD", calls[1].args[1])
        self.assertTrue(all("fixture" not in call.args[1] for call in calls))

    def test_reject_nontradeable_wrong_market_and_incomplete_previous_bar(self):
        for key, value in (("tradeable", False), ("instrument", "USD_JPY"),
                           ("asks", [{"price": "1.01"}])):
            with self.subTest(key=key), self.assertRaises(ValueError):
                _decode("EUR_USD", self.candles,
                        {"prices": [{**self.prices["prices"][0], key: value}]}, self.now)
        self.candles["candles"][0]["complete"] = False
        with self.assertRaises(ValueError):
            _decode("EUR_USD", self.candles, self.prices, self.now)

    @patch("oanda_feed.http.client.HTTPSConnection")
    def test_no_redirect_or_credential_in_errors(self, connect):
        connect.return_value.getresponse.return_value.status = 302
        with self.assertRaisesRegex(RuntimeError, "^OANDA pricing returned HTTP 302$"):
            fetch_market(INSTRUMENTS["eurusd"], self.now, 100)
        self.assertEqual(connect.return_value.request.call_count, 1)
        with patch.dict(os.environ, {"OANDA_ENVIRONMENT": "other"}):
            with self.assertRaises(RuntimeError):
                fetch_market(INSTRUMENTS["eurusd"], self.now, 100)
        self.assertEqual(connect.call_count, 1)

    def test_stale_quotes_fail_refresh_without_publishing_old_files(self):
        sides, _, bid, ask = _decode("EUR_USD", self.candles, self.prices, self.now)
        stale = self.now - timedelta(minutes=3)
        with tempfile.TemporaryDirectory() as directory, patch(
            "oanda_feed.fetch_market", return_value=(sides, stale, bid, ask)
        ):
            with self.assertRaisesRegex(RuntimeError, "no complete"):
                refresh(Path(directory), instruments=["eurusd"], now=self.now)
            self.assertFalse(list(Path(directory).glob("*.csv")))
