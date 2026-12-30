"""Only eToro public API market data and the demo portfolio. No configurable host."""
from __future__ import annotations

import math
import os
import time
import uuid
from datetime import datetime, timezone

from wickless_bot import Bar

BASE = "https://public-api.etoro.com"
IDS = {"eurusd": 1, "gbpusd": 2, "nzdusd": 3, "usdcad": 4,
       "usdjpy": 5, "usdchf": 6, "audusd": 7, "xauusd": 18}
UTC = timezone.utc


def instant(value):
    stamp = datetime.fromisoformat(value)
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)).astimezone(UTC)


def bar(row, key):
    stamp = instant(row[key])
    o, h, low, c = (float(row[field]) for field in ("open", "high", "low", "close"))
    if stamp.timestamp() % 900 or not 0 < low <= min(o, c) <= max(o, c) <= h < math.inf:
        raise ValueError("Invalid eToro candle")
    return Bar(stamp, o, h, low, c)


class Failure(RuntimeError):
    pass


class Feed:
    def __init__(self):
        if os.getenv("ETORO_MODE") != "demo":
            raise Failure("Only demo mode is supported")
        self.headers = {"x-api-key": os.environ["ETORO_PUBLIC_KEY"],
                        "x-user-key": os.environ["ETORO_USER_KEY"], "Content-Type": "application/json"}
        if not all(self.headers.values()):
            raise Failure("eToro configuration missing")
        self.last = 0.0

    def request(self, path, *, params=None, body=None, reference=None):
        if any(c in path for c in ("..", "%", "?", "#", "\\")):
            raise Failure("Invalid endpoint")
        order = path == "/api/v2/trading/execution/demo/orders"
        if order:
            if (os.getenv("ETORO_MODE") != "demo" or os.getenv("WICKLESS_DEMO") != "enabled"
                    or not reference or not body or body.get("action") != "open"
                    or not body.get("takeProfitRate") or not body.get("stopLossRate")):
                raise Failure("Demo submission disabled or missing protection")
        elif body is not None:
            if path != "/api/v2/trading/info/demo/eligibility":
                raise Failure("Unsupported POST")
        elif not path.startswith(("/api/v1/market-data/", "/api/v1/data/instruments/",
                                  "/api/v2/market-data/", "/api/v1/trading/info/demo/",
                                  "/api/v2/trading/info/demo/", "/api/v1/trading/info/trade/demo/")):
            raise Failure("Unsupported GET")
        import requests
        time.sleep(max(0, 0.7 - (time.monotonic() - self.last)))
        self.last = time.monotonic()
        try:
            r = requests.request("POST" if body is not None else "GET", BASE + path,
                                 headers={**self.headers, "x-request-id": str(reference or uuid.uuid4())},
                                 params=params, json=body, timeout=(5, 24), allow_redirects=False)
            if r.status_code != 200:
                raise Failure(f"eToro HTTP {r.status_code}")
            return r.json()
        except (requests.RequestException, ValueError):
            raise Failure("eToro request or response unavailable") from None

    def quotes(self, instruments):
        ids = {IDS[key]: key for key in instruments}
        data = self.request("/api/v2/market-data/rates", params={"instrumentIds": ",".join(map(str, ids))})
        quotes = {}
        for item in data["results"]:
            key = ids[item["instrumentId"]]
            if key in quotes:
                raise Failure("Duplicate eToro quote")
            bid, ask = float(item["bid"]), float(item["ask"])
            if item["quoteType"] == "realtime" and 0 < bid <= ask < math.inf:
                quotes[key] = (instant(item["date"]), bid, ask)
        return quotes

    def chart(self, key):
        i = IDS[key]
        reply = self.request(f"/api/v1/market-data/instruments/{i}/history/candles/desc/FifteenMinutes/1000")
        block, = reply["candles"]
        if (reply["interval"] != "FifteenMinutes" or block["instrumentId"] != i
                or any(x["instrumentID"] != i for x in block["candles"])):
            raise Failure("Wrong eToro chart")
        bars = sorted((bar(x, "fromDate") for x in block["candles"]), key=lambda x: x.timestamp)
        if len(bars) < 480 or len({b.timestamp for b in bars}) != len(bars):
            raise Failure("Insufficient or duplicate eToro candles")
        return bars

    def history(self, key, start, end, side):
        i = IDS[key]
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        reply = self.request(f"/api/v1/data/instruments/{i}/candles", params={
            "interval": "15m", "side": side, "limit": 1000,
            "from": start.strftime(fmt), "to": end.strftime(fmt)})
        if (reply["instrumentId"] != i or reply["side"] != side or reply["interval"] != "15m"
                or reply["pagination"]["hasNext"] is not False):
            raise Failure("Incorrect or truncated eToro history")
        rows = [bar(x, "time") for x in reply["results"]]
        if len({x.timestamp for x in rows}) != len(rows) or any(not start <= x.timestamp <= end for x in rows):
            raise Failure("Duplicate or out of range eToro history")
        return {x.timestamp: x for x in rows if x.timestamp < end}

    def portfolio(self):
        return self.request("/api/v1/trading/info/demo/portfolio")["clientPortfolio"]

    def rules(self, keys):
        data = self.request("/api/v2/trading/info/demo/eligibility",
                            body={"instrumentIds": [IDS[k] for k in keys]})
        if data["currency"].lower() != "usd":
            raise Failure("Expected a USD demo account")
        return {x["instrumentId"]: x for x in data["eligibilities"]}


def check():
    api = Feed()
    for key, identifier in IDS.items():
        symbol = "GOLD" if key == "xauusd" else key.upper()
        values = api.request("/api/v1/market-data/search", params={"internalSymbolFull": symbol})
        if [x["instrumentId"] for x in values["items"] if x["internalSymbolFull"] == symbol] != [identifier]:
            raise Failure("Instrument mapping failed")
    api.portfolio()
    print("Verified demo access and", len(api.rules(IDS)), "instrument rules")
    print("Realtime quotes", sorted(api.quotes(IDS)))
    for key in IDS:
        print(key, "chart candles", len(api.chart(key)))


if __name__ == "__main__":
    check()
