import io
import json
import urllib.error
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import fxopen_feed as fx
from live_data import refresh
from wickless_bot import INSTRUMENTS, Bar


class FXOpenTests(unittest.TestCase):
    now = datetime(2026, 12, 29, 10, 1, tzinfo=timezone.utc)
    boundary = int(now.replace(minute=0).timestamp() * 1000)

    def tick(self, ms=None, *, bid=1.10, ask=1.11):
        return {"Symbol": "EURUSD", "Timestamp": self.boundary + 59000 if ms is None else ms,
                "IndicativeTick": False, "TickType": "Normal",
                "BestBid": {"Price": bid, "Type": "Bid"}, "BestAsk": {"Price": ask, "Type": "Ask"}}

    def bars(self, price):
        return [Bar(self.now.replace(minute=0) - i * fx.STEP, *([price] * 4))
                for i in range(999, -1, -1)]

    def test_paired_candles_and_independent_live_tick(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"WICKLESS_DATA_FEED": "fxopen"}), \
                patch.object(fx, "_bars", side_effect=[self.bars(1.1), self.bars(1.11)]), \
                patch.object(fx, "_get", return_value=[self.tick(bid=1.12, ask=1.13)]) as request:
            result = refresh(Path(tmp), instruments=["eurusd"], now=self.now)
            request.assert_called_once_with("/tick/EURUSD")
            rows = result["eurusd"].read_text().splitlines()
            self.assertEqual(float(rows[-2].split(",")[-1]), 1.1)
            self.assertEqual(float(rows[-1].split(",")[-1]), 1.12)
            quote = json.loads((Path(tmp) / "eurusd-quote-live.json").read_text())
            self.assertEqual(quote["ask"], 1.13)
            self.assertIn("FXOpen", quote["source"])

    def test_rate_limit_retry_is_bounded(self):
        def limit(delay):
            return urllib.error.HTTPError("https://example.org", 429, "busy",
                                          {"Retry-After": delay}, None)

        with patch.object(fx.time, "sleep") as sleep, patch.object(fx.urllib.request, "urlopen") as get:
            ok = io.BytesIO(b"[]")
            ok.status = 200
            get.side_effect = [limit("5"), ok]
            self.assertEqual(fx._get("/tick/EURUSD"), [])
            sleep.assert_called_once_with(5)
            get.side_effect = [limit("60"), limit("4"), limit("4")]
            with self.assertRaisesRegex(RuntimeError, "429"):
                fx._get("/tick/EURUSD")
            self.assertEqual(get.call_count, 3)
            with self.assertRaisesRegex(RuntimeError, "429"):
                fx._get("/tick/EURUSD")
            self.assertEqual(get.call_count, 5)
            self.assertEqual(sleep.call_count, 2)

    def test_recheck_only_forming_pair_once_and_fail_closed(self):
        bids, asks = self.bars(1.1), self.bars(1.11)
        bids[-1] = self.bars(1.12)[-1]
        for last, valid in [(self.bars(1.1)[-1:], True), (bids[-1:], False),
                            (bids[-2:-1], False), ([], False)]:
            with self.subTest(last=last), patch.object(fx.time, "sleep") as sleep, \
                    patch.object(fx, "_bars", side_effect=[bids, asks, last, asks[-1:]]) as bars:
                if valid:
                    found = fx.fetch_market(INSTRUMENTS["eurusd"], self.now, 20160)
                    self.assertEqual(found["BID"][-1]["open"], 1.1)
                    self.assertEqual([c.args[-1] for c in bars.call_args_list], [-1000, -1000, -1, -1])
                else:
                    with self.assertRaises(ValueError):
                        fx.fetch_market(INSTRUMENTS["eurusd"], self.now, 20160)
                sleep.assert_called_once_with(1)

    def test_invalid_tick_rejected(self):
        for tick in (None, {}, self.tick(bid=1.12), self.tick(self.boundary-1),
                     self.tick(ask=float("nan")), {**self.tick(), "IndicativeTick": True}):
            with self.subTest(tick=tick), self.assertRaises(ValueError):
                fx.quote(tick, self.now)
        with patch.object(fx, "_get", return_value=[self.tick(), self.tick()]):
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                fx.ticks(["EURUSD"])

    def test_reject_missing_close_or_current_bar_and_misaligned_sides(self):
        bars = self.bars(1.1)
        for bids, asks in [(bars[:-1], bars[:-1]), (bars[:-2]+bars[-1:], bars[:-2]+bars[-1:]),
                           (bars[:-1], bars[1:]), (bars[-3:], bars[-3:])]:
            with patch.object(fx, "_bars", side_effect=[bids, asks]), self.assertRaises(ValueError):
                fx.fetch_market(INSTRUMENTS["eurusd"], self.now, 20160)

    def test_only_closed_anomaly_can_be_rebuilt_with_complete_tick_history(self):
        before = self.boundary-900000
        bids, asks = self.bars(1.14)[-2:-1], self.bars(1.11)[-2:-1]
        ticks = [self.tick(before, bid=1.14), self.tick(before+1),
                 self.tick(before+2, bid=1.13, ask=1.15), self.tick(self.boundary)]
        with patch.object(fx, "_get", return_value={"Symbol":"EURUSD", "Ticks":ticks}):
            fx._pair("EURUSD", bids, asks, self.now)
            self.assertEqual((bids[0].open, bids[0].close), (1.1, 1.13))
            self.assertEqual((asks[0].open, asks[0].close), (1.11, 1.15))
        with patch.object(fx, "_get", return_value={"Symbol":"EURUSD","Ticks":ticks[:-1]}):
            with self.assertRaises(ValueError):
                fx._rebuild("EURUSD", bids[0].timestamp)
        with self.assertRaisesRegex(ValueError, "current"):
            fx._pair("EURUSD", self.bars(1.2)[-1:], self.bars(1.11)[-1:], self.now)

    def test_wrong_symbol_invalid_ohlc_and_disordered_times(self):
        bar = dict(Timestamp=self.boundary, Open=1, High=2, Low=1, Close=1)
        for data in ({"Symbol":"USDCHF","Bars":[bar]}, {"Symbol":"EURUSD","Bars":[bar,bar]},
                     {"Symbol":"EURUSD","Bars":[{**bar,"High":0}]}):
            with patch.object(fx, "_get", return_value=data), self.assertRaises(ValueError):
                fx._bars("EURUSD", "bid", self.now, -1000)

    def test_failed_refresh_never_uses_stale_quote(self):
        now = self.now.replace(minute=10)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"WICKLESS_DATA_FEED":"fxopen"}), \
                patch.object(fx, "_bars", side_effect=[self.bars(1.1), self.bars(1.11)]), \
                patch.object(fx, "_get", return_value=[self.tick()]):
            with self.assertRaisesRegex(RuntimeError, "no complete"):
                refresh(Path(tmp), instruments=["eurusd"], now=now)
            self.assertFalse(list(Path(tmp).glob("*.csv")))
