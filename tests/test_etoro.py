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

from unittest.mock import Mock
import etoro_demo as demo


def sample(key="eurusd"):
    return dict(key=key, buy=True, entry=1.12001, ask=1.12001, bid=1.12, stop=1.11901, target=1.12201,
                signal=NOW.isoformat(), quote_time=NOW.isoformat())


def rules():
    return dict(instrumentId=1, symbol="EURUSD", allowOpenPosition=True, tradeUnitType="units",
                allowedOrderQuantityType="all", unitsQuantityType="fractional", maxUnitsPerOrder=200000,
                minPositionExposure=1000, leverageConfigs=[
                    dict(direction="long", isPotential=False, allowStopLossTakeProfit=True,
                         settlementType="cfd", leverageValues=[1,10,20,50], minPositionAmount=25,
                         minStopLossPercentage=1, maxStopLossPercentage=50, minTakeProfitPercentage=0,
                         maxTakeProfitPercentage=1000)])


class DemoTests(unittest.TestCase):
    def test_precise_protected_size(self):
        body = demo.plan(sample(), rules(), 5000, 3000)
        self.assertEqual(20, body["leverage"])
        self.assertEqual(1.11901, body["stopLossRate"])
        self.assertEqual(1.12201, body["takeProfitRate"])
        self.assertLessEqual(demo.loss("eurusd", body["units"], 1.12003, 1.11901), 50)
        self.assertAlmostEqual(demo.loss("usdjpy", 100000, 150.15, 150), 100)
        self.assertIsNone(demo.plan(sample(), rules(), 5000, 1))
        self.assertIsNone(demo.plan(sample(), rules(), 10001, 100000))

    def test_reserve_before_request_no_retry_on_timeout(self):
        api, store = Mock(), Mock()
        api.request.side_effect = Failure("timeout")
        state = {"trades": {}}
        body = demo.plan(sample(), rules(), 5000, 3000)
        with patch.object(demo, "now", return_value=NOW):
            with self.assertRaises(Failure):
                demo.submit(api, store, state, sample(), body, 5000)
            demo.submit(api, store, state, sample(), body, 5000)
            demo.submit(api, store, state, sample("gbpusd"), dict(body, instrumentId=2), 5001)
            self.assertEqual(demo.budget(state), 5000)
            with self.assertRaises(Failure):
                demo.submit(api, store, state, sample("gbpusd"), dict(body, instrumentId=2), 5000)
        self.assertEqual(2, store.write.call_count)
        self.assertEqual(2, api.request.call_count)
        self.assertEqual(demo.budget(state), 0)
        self.assertEqual(api.request.call_args.args[0], "/api/v2/trading/execution/demo/orders")

    def test_conflict_fails_before_submission(self):
        api, store = Mock(), Mock()
        store.write.side_effect = RuntimeError("conflict")
        with self.assertRaises(RuntimeError):
            demo.submit(api, store, {"trades": {}}, sample(), demo.plan(sample(), rules(), 5000, 3000), 5000)
        api.request.assert_not_called()

    def test_ignore_unrelated_positions_and_history(self):
        self.assertEqual(demo.occupied(dict(positions=[{"instrumentID": 18}], orders=[{"instrumentID": 1}],
                                            ordersForOpen=[], entryOrders=[], stockOrders=[])), {18,1})
        api = Mock()
        t = dict(sample(), reserved=5000, order=4, status="pending")
        state = {"trades": {"ref": t}}
        info = dict(orderId=4, asset={"instrumentId": 1}, transaction="buy", status={"name": "Filled"},
                    positionExecutions=[dict(positionId=15, stopLossRate=t["stop"], takeProfitRate=t["target"],
                                             openingData=dict(avgPrice=1.12002, units=45000, openTime=NOW.isoformat()))])
        closed = dict(instrumentId=1, positionId=15, isBuy=True, units=45000, netProfit=-45.23,
                      closeRate=1.11901, closeTimestamp=NOW.isoformat(), orderId=4)
        api.request.side_effect = [[dict(closed, orderId=9)], info, [closed]]
        demo.reconcile(api, state)
        self.assertEqual(t["status"], "open")
        self.assertAlmostEqual(t["slippage"], 0.00001)
        self.assertEqual(demo.budget(state), 5000)
        demo.reconcile(api, state)
        self.assertEqual(t["net"], -45.23)
        self.assertEqual(demo.budget(state), 10000)
