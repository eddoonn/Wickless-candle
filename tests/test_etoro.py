from datetime import datetime, timedelta, timezone
import os
import unittest
from unittest.mock import patch

from autoresearch.etoro_archive import packed, validate
from etoro_feed import Feed, Failure, bar

NOW = datetime(2025, 1, 2, tzinfo=timezone.utc)


class FeedTests(unittest.TestCase):
    def test_no_real_api_or_unprotected_submission(self):
        with patch.dict(os.environ, ETORO_MODE="real"):
            with self.assertRaises(Failure):
                Feed()
        with patch.dict(os.environ, ETORO_MODE="demo", ETORO_PUBLIC_KEY="test", ETORO_USER_KEY="test"):
            for path in ("/api/v2/trading/execution/real/orders", "/api/v2/trading/execution/demo/orders",
                         "/api/v1/market-data/../../trading/execution/real/orders"):
                with self.assertRaises(Failure):
                    Feed().request(path, body={})

    def test_missing_pair_or_month_fails(self):
        row = dict(time=NOW.isoformat(), open=1, low=1, high=1.2, close=1.1)
        side = {NOW: bar(row, "time")}
        with self.assertRaises(ValueError):
            packed("EURUSD", side, {})
        with self.assertRaises(ValueError):
            validate(packed("EURUSD", side, side), "EURUSD")

    def test_truncated_or_wrong_side(self):
        api = Feed.__new__(Feed)
        reply = dict(instrumentId=1, side="bid", interval="15m", pagination={"hasNext": True}, results=[])
        api.request = lambda *args, **kwargs: reply
        for side in ("ask", "bid"):
            with self.assertRaises(Failure):
                api.history("eurusd", NOW, NOW + timedelta(days=1), side)
        reply["pagination"]["hasNext"] = False
        with self.assertRaises(Failure):
            api.history("eurusd", NOW, NOW + timedelta(days=1), "ask")
