"""Optional OANDA v20 market data. Only the two pricing GETs are supported."""

from __future__ import annotations

import http.client
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from wickless_bot import Bar, InstrumentProfile, TIMEFRAME_MINUTES, validate_bar


HOSTS = {"practice": "api-fxpractice.oanda.com", "live": "api-fxtrade.oanda.com"}
INTERVAL = timedelta(minutes=TIMEFRAME_MINUTES)


def _utc(raw: str) -> datetime:
    stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Missing timestamp timezone")
    return stamp.astimezone(timezone.utc)


def _get(connection, path, token):
    # No redirects, arbitrary hosts, request bodies, response bodies in logs,
    # or raw network exceptions containing account paths.
    connection.request("GET", path, headers={"Authorization": f"Bearer {token}"})
    response = connection.getresponse()
    if response.status != 200:
        raise RuntimeError(f"OANDA pricing returned HTTP {response.status}")
    return json.loads(response.read())


def _bars(symbol, candles, boundary, *, historical=False):
    if candles["instrument"] != symbol or candles["granularity"] != "M15":
        raise ValueError("Unexpected OANDA market or granularity")
    sides = {"BID": [], "ASK": []}
    previous = None
    last_complete = None
    for item in candles["candles"]:
        stamp = _utc(item["time"])
        if historical and stamp == boundary:
            continue  # Exclude any inclusive end point before paging again.
        if stamp.timestamp() % INTERVAL.total_seconds() or (previous and stamp <= previous):
            raise ValueError("Invalid OANDA candle timestamp")
        if stamp > boundary or item["complete"] is not (stamp < boundary):
            raise ValueError("Inconsistent OANDA candle finality")
        if item["complete"]:
            last_complete = stamp
        previous = stamp
        for side, rows in sides.items():
            values = item[side.lower()]
            bar = Bar(stamp, *(float(values[field]) for field in "ohlc"))
            validate_bar(bar)
            rows.append({
                "timestamp": int(stamp.timestamp() * 1000), "open": bar.open,
                "high": bar.high, "low": bar.low, "close": bar.close,
            })
        if any(sides["ASK"][-1][k] < sides["BID"][-1][k]
               for k in ("open", "high", "low", "close")):
            raise ValueError("Crossed OANDA candle")
    if historical:
        return sides
    if last_complete != boundary - INTERVAL or previous != boundary:
        raise ValueError("OANDA has not supplied the latest close and current price path")
    return sides


def _decode(symbol, candles, prices, now):
    book = next((p for p in prices["prices"] if p["instrument"] == symbol), None)
    if not book or book.get("tradeable") is not True:
        raise ValueError("OANDA market is unavailable or not tradeable")
    bid = max(float(row["price"]) for row in book["bids"])
    ask = min(float(row["price"]) for row in book["asks"])
    if not (0 < bid <= ask and math.isfinite(ask)):
        raise ValueError("Invalid OANDA spread")
    observed = _utc(book["time"])
    boundary = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
    # Keep the open bar only to check price excursions after a signal. The
    # strategy separately requires close_time <= as_of before detecting setups.
    sides = _bars(symbol, candles, boundary)
    if observed < boundary:
        raise ValueError("OANDA has not supplied a current quote")
    return sides, observed, bid, ask


def _credentials():
    environment = os.getenv("OANDA_ENVIRONMENT", "practice").strip().lower()
    token = os.getenv("OANDA_API_TOKEN", "").strip()
    account = os.getenv("OANDA_ACCOUNT_ID", "").strip()
    if environment not in HOSTS or not token or not re.fullmatch(r"[0-9]+(?:-[0-9]+)*", account):
        raise RuntimeError("Check OANDA_ENVIRONMENT, OANDA_ACCOUNT_ID and OANDA_API_TOKEN")
    return HOSTS[environment], account, token


def history(instrument: InstrumentProfile, start: datetime, end: datetime):
    """Read completed BID and ASK bars for a bounded research window only."""
    if not start < end <= datetime.now(timezone.utc):
        raise ValueError("Expected a historical window")
    host, account, token = _credentials()
    symbol = f"{instrument.base_currency}_{instrument.quote_currency}"
    connection = http.client.HTTPSConnection(host, timeout=30)
    result = {"BID": [], "ASK": []}
    try:
        while start < end:
            until = min(start + timedelta(days=35), end)
            query = urlencode({
                "price": "BA", "granularity": "M15", "smooth": "false",
                "from": start.isoformat().replace("+00:00", "Z"),
                "to": until.isoformat().replace("+00:00", "Z"),
            })
            raw = _get(connection, f"/v3/accounts/{account}/instruments/{symbol}/candles?{query}", token)
            page = _bars(symbol, raw, until, historical=True)
            for side, rows in page.items():
                for row in rows:
                    stamp = datetime.fromtimestamp(row["timestamp"] / 1000, timezone.utc)
                    if stamp < start:
                        raise ValueError("Unexpected bar before requested page")
                    result[side].append(Bar(stamp, row["open"], row["high"], row["low"], row["close"]))
            start = until
    except (OSError, http.client.HTTPException, ValueError, KeyError, AttributeError,
            TypeError, OverflowError):
        raise RuntimeError(f"OANDA history unavailable or incomplete for {symbol}") from None
    finally:
        connection.close()
    return result["BID"], result["ASK"]


def fetch_market(instrument: InstrumentProfile, now: datetime, lookback: int):
    host, account, token = _credentials()
    symbol = f"{instrument.base_currency}_{instrument.quote_currency}"
    prefix = f"/v3/accounts/{account}"
    query = urlencode({
        "price": "BA", "granularity": "M15", "smooth": "false",
        "from": (now - timedelta(minutes=lookback)).isoformat().replace("+00:00", "Z"),
    })
    connection = http.client.HTTPSConnection(host, timeout=15)
    try:
        candles = _get(connection, f"{prefix}/instruments/{symbol}/candles?{query}", token)
        prices = _get(connection, f"{prefix}/pricing?instruments={symbol}", token)
        return _decode(symbol, candles, prices, now)
    except (OSError, http.client.HTTPException, ValueError, KeyError, AttributeError,
            TypeError, OverflowError):
        raise RuntimeError("OANDA pricing unavailable or incomplete") from None
    finally:
        connection.close()
