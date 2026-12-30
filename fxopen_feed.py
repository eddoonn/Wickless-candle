"""Read-only FXOpen TickTrader public M15 bid/ask bars and live ticks."""
from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.client import HTTPException

from wickless_bot import Bar, validate_bar

BASE = "https://ttlivewebapi.fxopen.net/api/v2/public"
UTC = timezone.utc
STEP = timedelta(minutes=15)
FIELDS = ("Open", "High", "Low", "Close")


def _get(path):
    req = urllib.request.Request(BASE + path, headers={
        "Accept": "application/json", "User-Agent": "Wickless-M15/1",
    })
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=18) as response:
                if response.status != 200:
                    raise RuntimeError(f"FXOpen HTTP {response.status}")
                return json.load(response)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 429 and attempt == 0:
                # Keep the retry inside the quote freshness budget. Leave
                # longer or non-numeric Retry-After values to the next scan.
                delay = (exc.headers or {}).get("Retry-After", "8").strip()
                if delay.isascii() and delay.isdigit() and len(delay) <= 2 and int(delay) <= 20:
                    time.sleep(max(1, int(delay)))
                    continue
            raise RuntimeError(f"FXOpen HTTP {exc.code}") from exc
        except (OSError, ValueError, HTTPException) as exc:
            raise RuntimeError(f"FXOpen market data unavailable ({type(exc).__name__})") from exc


def _time(value):
    if type(value) is not int or not 0 < value < 4102444800000:
        raise ValueError("Invalid FXOpen millisecond timestamp")
    return datetime.fromtimestamp(value / 1000, UTC)


def _bars(symbol, side, stamp, count):
    query = urllib.parse.urlencode({"timestamp": int(stamp.timestamp() * 1000), "count": count})
    payload = _get(f"/quotehistory/{symbol}/M15/bars/{side}?{query}")
    try:
        if payload["Symbol"] != symbol or not isinstance(payload["Bars"], list):
            raise ValueError("Unexpected FXOpen history")
        result = []
        for row in payload["Bars"]:
            ts = _time(row["Timestamp"])
            if ts.timestamp() % 900 or (result and ts <= result[-1].timestamp):
                raise ValueError("Invalid FXOpen M15 sequence")
            bar = Bar(ts, *(float(row[field]) for field in FIELDS))
            validate_bar(bar)
            result.append(bar)
        return result
    except (KeyError, TypeError, OverflowError) as exc:
        raise ValueError("Malformed FXOpen bar") from exc


def _rebuild(symbol, opened):
    """Rebuild a closed candle only when the raw feed spans its full interval."""
    cursor = int(opened.timestamp() * 1000)
    stop = cursor + 900000
    prices = []
    for _ in range(12):
        payload = _get(f"/quotehistory/{symbol}/ticks?timestamp={cursor}&count=1000")
        if not isinstance(payload, dict) or payload.get("Symbol") != symbol:
            raise ValueError("Unexpected FXOpen tick history")
        previous = cursor - 1
        for entry in payload.get("Ticks") or []:
            if not isinstance(entry, dict):
                raise ValueError("Malformed FXOpen historical tick")
            stamp = _time(entry.get("Timestamp"))
            ms = entry["Timestamp"]
            if ms < previous or ms < cursor:
                raise ValueError("FXOpen tick sequence out of order")
            previous = ms
            if ms >= stop:
                if not prices:
                    raise ValueError("No usable FXOpen ticks for candle")
                return tuple(Bar(opened, p[0], max(p), min(p), p[-1]) for p in zip(*prices))
            try:
                _, bid, ask = quote(entry, stamp)
            except ValueError:
                continue
            prices.append((bid, ask))
        # Refetch the last millisecond to capture ticks sharing a timestamp.
        if previous <= cursor:
            break
        cursor = previous
    raise ValueError("FXOpen tick history did not cover the whole closed candle")


def _crossed(bid, ask, boundary):
    # Only finish_market can compare forming closes from a single paired tick.
    return any(getattr(bid, k.lower()) > getattr(ask, k.lower())
               for k in FIELDS if k != "Close" or bid.close_time <= boundary)


def _pair(symbol, bids, asks, boundary):
    if not bids or len(bids) != len(asks):
        raise ValueError("Incomplete FXOpen bid/ask history")
    for index, (bid, ask) in enumerate(zip(bids, asks)):
        if bid.timestamp != ask.timestamp:
            raise ValueError("Mismatched FXOpen timestamps")
        if _crossed(bid, ask, boundary):
            if bid.close_time > boundary:
                raise ValueError("Crossed current FXOpen candle")
            bids[index], asks[index] = _rebuild(symbol, bid.timestamp)
            print(f"{symbol} rebuilt crossed candle {bid.timestamp.isoformat()} from paired ticks")


def fetch_market(instrument, now, lookback):
    """Keep the forming candle for the entry path, never for signal detection."""
    boundary = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
    start = boundary - timedelta(minutes=lookback)
    sides = [_bars(instrument.symbol, side, now, -1000) for side in ("bid", "ask")]
    sides = [[bar for bar in bars if bar.timestamp >= start] for bars in sides]
    # The open bar can change between requests. Only retry that single pair,
    # then apply exactly the same validation as for the original snapshots.
    if (all(rows and rows[-1].timestamp == boundary for rows in sides)
            and _crossed(sides[0][-1], sides[1][-1], boundary)):
        time.sleep(1)
        for rows, side in zip(sides, ("bid", "ask")):
            latest = _bars(instrument.symbol, side, now, -1)
            if len(latest) != 1 or latest[0].timestamp != boundary:
                raise ValueError("FXOpen forming candle changed during retry")
            rows[-1] = latest[0]
    _pair(instrument.symbol, *sides, boundary)
    bids, _ = sides
    if len(bids) < 2 or bids[-1].timestamp != boundary or bids[-2].close_time != boundary:
        raise ValueError("FXOpen missing latest close or current candle")
    if bids[0].timestamp > start + timedelta(days=4) or len(bids) < 5 * 96:
        raise ValueError("FXOpen indicator history too short")
    return {
        key: [dict(timestamp=int(b.timestamp.timestamp() * 1000), open=b.open,
                   high=b.high, low=b.low, close=b.close) for b in bars]
        for key, bars in zip(("BID", "ASK"), sides)
    }


def ticks(symbols):
    payload = _get("/tick/" + urllib.parse.quote(" ".join(symbols)))
    if not isinstance(payload, list):
        raise ValueError("Malformed FXOpen tick list")
    result = {}
    for row in payload:
        if not isinstance(row, dict) or row.get("Symbol") not in symbols:
            continue
        symbol = row["Symbol"]
        if symbol in result:
            raise ValueError("Duplicate FXOpen tick")
        result[symbol] = row
    return result


def quote(row, now):
    try:
        if row["IndicativeTick"] is not False or row["TickType"] != "Normal":
            raise ValueError("FXOpen quote is indicative or closed")
        if row["BestBid"]["Type"] != "Bid" or row["BestAsk"]["Type"] != "Ask":
            raise ValueError("Unexpected FXOpen quote sides")
        bid, ask = float(row["BestBid"]["Price"]), float(row["BestAsk"]["Price"])
        stamp = _time(row["Timestamp"])
        if stamp.timestamp() // 900 != now.timestamp() // 900:
            raise ValueError("FXOpen quote outside current candle")
        if not 0 < bid <= ask or not math.isfinite(ask):
            raise ValueError("Invalid FXOpen spread")
        return stamp, bid, ask
    except (KeyError, TypeError, OverflowError) as exc:
        raise ValueError("Missing or malformed FXOpen quote") from exc


def finish_market(sides, tick, now):
    stamp, bid, ask = quote(tick, now)
    for key, price in (("BID", bid), ("ASK", ask)):
        current = sides[key][-1]
        if current["timestamp"] != int(stamp.timestamp() // 900) * 900000:
            raise ValueError("FXOpen tick and forming candle differ")
        current.update(close=price, high=max(current["high"], price), low=min(current["low"], price))
    if any(sides["BID"][-1][k] > sides["ASK"][-1][k] for k in ("open", "high", "low", "close")):
        raise ValueError("Crossed current FXOpen candle")
    return stamp, bid, ask


def history(instrument, start, end):
    """Fetch a paired half-open historical interval using inclusive forward pages."""
    sides = []
    for side in ("bid", "ask"):
        bars = []
        cursor = start
        while cursor < end:
            page = _bars(instrument.symbol, side, cursor, 1000)
            if not page:
                break
            if page[0].timestamp < cursor:
                raise ValueError("FXOpen history did not advance")
            bars.extend(bar for bar in page if bar.timestamp < end)
            cursor = page[-1].close_time
        sides.append(bars)
    _pair(instrument.symbol, *sides, end)
    return tuple(sides)
