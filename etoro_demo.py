"""Wickless production setups on eToro charts. Only new, protected demo positions."""
from __future__ import annotations

import gzip
import json
import math
import os
import sys
import uuid
from datetime import datetime, timedelta

import no_wick_research as engine
from etoro_feed import Feed, Failure, IDS, UTC, instant
from etoro_store import Store
from production_session import in_production_session
from wickless_bot import INSTRUMENTS, evaluate_risk_integrity, validate_webhook_url

LEDGER = "demo-v1"
CAP = 10000  # USD cents shared by all open and unresolved Wickless orders.
MAX_AGE = 300
MAX_QUOTE = 30


def now():
    return datetime.now(UTC)


def loss(key, units, entry, stop):
    # Units are in base currency. Convert quote P&L back to USD conservatively.
    conversion = min(entry, stop) if key.startswith("usd") else 1.0
    return abs(entry - stop) * units / conversion


def setup(key, chart, quote, current):
    """Classify the last closed chart candle. Price execution at the actual quote."""
    stamp, bid, ask = quote
    if not 0 <= (current - stamp).total_seconds() <= MAX_QUOTE or not 0 < bid <= ask < math.inf:
        return None
    bars = [b for b in chart if b.close_time <= current]
    if len(bars) < 480:
        return None
    bar = bars[-1]
    cfg = engine.NoWickConfig(instrument=key)
    if (not 0 <= (current - bar.close_time).total_seconds() <= MAX_AGE
            or stamp < bar.close_time or not in_production_session(bar, cfg)
            or bars[-2].close_time != bar.timestamp or bar.timestamp.weekday() >= 5):
        return None
    pattern = engine.classify_wickless(bar, tick_size=cfg.profile.tick_size, tolerance_ticks=cfg.tolerance_ticks)
    if not pattern:
        return None
    buy = pattern.signal_side == "BUY"
    trend = engine.trend_series(bars, filter_name=cfg.trend_filter, ema_length=cfg.ema_length,
                                slope_lookback=cfg.ema_slope_lookback)[-1]
    if trend != (1 if buy else -1):
        return None
    atr = engine.atr_series(bars, cfg.atr_period)[-1]
    entry = ask if buy else bid
    order, error = engine._order_from_signal(
        bar=bar, index=len(bars)-1, pattern=pattern, trend=trend, pivot_low=None,
        pivot_high=None, atr_15m=atr, config=cfg, origin_price=entry)
    if error or not order or abs(entry - bar.close) > 0.25 * abs(bar.close - order.stop):
        return None
    # Ignore forming candles for pattern detection. Veto a setup already
    # invalidated on the chart since its close, including during a late scan.
    forming = [b for b in chart if b.timestamp == bar.close_time]
    if len(forming) != 1:
        return None
    low, high = sorted((order.stop, order.target))
    if (not low < min(bid, forming[0].low) or not max(ask, forming[0].high) < high
            or (not buy and forming[0].high + (ask - bid) >= order.stop)):
        return None
    status, _ = evaluate_risk_integrity(profile=cfg.profile, risk_distance=order.risk,
                                        atr_15m=atr, spread=ask-bid, slippage_ticks_per_side=cfg.slippage_ticks)
    if status:
        return None
    return {"key": key, "buy": buy, "signal": bar.close_time.isoformat(), "chart": bar.close,
            "quote_time": stamp.isoformat(), "bid": bid, "ask": ask, "entry": entry,
            "stop": order.stop, "target": order.target, "quality": round(order.quality_score, 1)}


def plan(signal, rule, cents, credit):
    key, buy = signal["key"], signal["buy"]
    entry, stop = signal["entry"], signal["stop"]
    if (rule["instrumentId"] != IDS[key] or rule["symbol"] != ("GOLD" if key == "xauusd" else key.upper())
            or not rule["allowOpenPosition"] or rule["tradeUnitType"] != "units"
            or rule["allowedOrderQuantityType"] not in ("all", "units") or not 0 < cents <= CAP):
        return None
    tick = INSTRUMENTS[key].tick_size
    adverse = entry + (1 if buy else -1) * max(2*tick, signal["ask"] - signal["bid"])
    precision = 10000 if rule["unitsQuantityType"] == "fractional" else 1
    units = math.floor(min(cents / 100 / loss(key, 1, adverse, stop),
                           float(rule["maxUnitsPerOrder"])) * precision) / precision
    exposure = units if key.startswith("usd") else units * entry
    if not units or exposure < rule["minPositionExposure"]:
        return None
    choices = []
    for cfg in rule["leverageConfigs"]:
        if (cfg["direction"] != ("long" if buy else "short") or cfg["isPotential"]
                or not cfg["allowStopLossTakeProfit"] or cfg["settlementType"] != "cfd"):
            continue
        for lev in cfg["leverageValues"]:
            if not 1 <= lev <= 30:
                continue
            margin = exposure / lev
            sl = abs(entry - stop) / entry * lev * 100
            tp = abs(entry - signal["target"]) / entry * lev * 100
            if (cfg["minPositionAmount"] <= margin <= credit
                    and cfg["minStopLossPercentage"] <= sl <= cfg["maxStopLossPercentage"]
                    and cfg["minTakeProfitPercentage"] <= tp <= cfg["maxTakeProfitPercentage"]):
                choices.append(lev)
    if not choices:
        return None
    return {"action": "open", "transaction": "buy" if buy else "sellShort", "instrumentId": IDS[key],
            "orderType": "mkt", "leverage": min(choices), "units": units, "orderCurrency": "usd",
            "stopLossRate": stop, "takeProfitRate": signal["target"]}


def occupied(portfolio):
    busy = set()
    for k in ("positions", "orders", "ordersForOpen", "entryOrders", "stockOrders"):
        for item in portfolio[k] or []:
            value = item.get("instrumentID", item.get("instrumentId"))
            if not value:
                raise Failure("Unidentified portfolio instrument")
            busy.add(int(value))
    return busy


def read(store):
    raw = store.read(LEDGER)
    if raw is None:
        raise Failure("Demo checkpoint not initialized")
    state = json.loads(gzip.decompress(raw))
    if state["version"] != 1 or not isinstance(state["trades"], dict):
        raise Failure("Invalid demo checkpoint")
    return state


def save(store, state):
    store.write(LEDGER, gzip.compress(json.dumps(state, allow_nan=False).encode(), mtime=0))


def budget(state):
    return max(0, CAP - sum(t["reserved"] for t in state["trades"].values()
                            if t["status"] not in ("closed", "rejected")))


def submit(api, store, state, signal, body, cents):
    key = signal["key"]
    ref = str(uuid.uuid5(uuid.NAMESPACE_URL, f"wickless/demo/{key}/{signal['signal']}"))
    if (body["instrumentId"] != IDS[key] or body["transaction"] != ("buy" if signal["buy"] else "sellShort")
            or body["stopLossRate"] != signal["stop"] or body["takeProfitRate"] != signal["target"]
            or body["orderType"] != "mkt" or not 0 < body["units"] < math.inf):
        raise Failure("Demo order does not match the setup")
    if (ref in state["trades"] or not 0 < cents <= budget(state)
            or loss(key, body["units"], signal["entry"], signal["stop"]) > cents / 100
            or any(t["key"] == key and t["status"] not in ("closed", "rejected")
                   for t in state["trades"].values())):
        return
    trade = {**signal, "requested": body["units"], "status": "pending", "reserved": cents}
    state["trades"][ref] = trade
    save(store, state)  # Crash or ambiguous network result must never cause a second POST.
    current = now()
    if (not 0 <= (current - instant(signal["quote_time"])).total_seconds() <= MAX_QUOTE
            or not 0 <= (current - instant(signal["signal"])).total_seconds() <= MAX_AGE):
        trade["status"] = "rejected"
        save(store, state)
        return
    try:
        result = api.request("/api/v2/trading/execution/demo/orders", body=body, reference=ref)
    except Failure as exc:
        if str(exc) not in {"eToro HTTP 400", "eToro HTTP 422"}:
            raise
        trade["status"] = "rejected"
        save(store, state)
        return
    if str(result["referenceId"]).lower() != ref:
        raise Failure("Unexpected eToro reference")
    trade["order"] = int(result["orderId"])
    save(store, state)

def record_fill(trade, price, units, when):
    if not 0 < price < math.inf or not 0 < units < math.inf:
        raise Failure("Invalid fill")
    trade.update(fill=price, units=units, opened=instant(when).isoformat(),
                 slippage=(price - trade["entry"]) * (1 if trade["buy"] else -1))
    trade["reserved"] = max(trade["reserved"], math.ceil(loss(
        trade["key"], units, price, trade["stop"]) * 100))


def reconcile(api, state):
    active = [(ref, t) for ref, t in state["trades"].items() if t["status"] in ("pending", "open")]
    if not active:
        return
    since = min(t["signal"] for _, t in active)[:10]
    history = api.request("/api/v1/trading/info/trade/demo/history",
                          params={"minDate": since, "pageSize": 100})
    if isinstance(history, dict):
        history = history["items"]
    for ref, t in active:
        if t["status"] == "pending":
            params = {"orderId": t["order"]} if "order" in t else {"referenceId": ref}
            info = api.request("/api/v2/trading/info/demo/orders:lookup", params=params)
            if (info["asset"]["instrumentId"] != IDS[t["key"]]
                    or info["transaction"] != ("buy" if t["buy"] else "sellShort")
                    or info["orderId"] != t.get("order", info["orderId"])):
                raise Failure("Unexpected order identity")
            t["order"] = info["orderId"]
            status = info["status"]["name"].lower()
            positions = info.get("positionExecutions") or []
            if not positions and status in {"rejected", "cancelled", "canceled", "expired", "failed"}:
                t["status"] = "rejected"
                continue
            if positions:
                p, = positions
                data = p["openingData"]
                t["position"] = p["positionId"]
                record_fill(t, float(data["avgPrice"]), float(data["units"]), data["openTime"])
                if status == "filled":
                    t["status"] = "open"
                if (p.get("stopLossRate") != t["stop"] or p.get("takeProfitRate") != t["target"]):
                    t["protection_warning"] = True
                    t["reserved"] = max(CAP, t["reserved"])
        if t["status"] != "open":
            continue
        matches = [r for r in history if r["orderId"] == t["order"] and r["positionId"] == t["position"]
                   and r["instrumentId"] == IDS[t["key"]] and r["isBuy"] == t["buy"]]
        if matches and math.isclose(sum(float(r["units"]) for r in matches), t["units"], abs_tol=1e-6):
            last = max(matches, key=lambda r: instant(r["closeTimestamp"]))
            t.update(status="closed", closed=instant(last["closeTimestamp"]).isoformat(),
                     net=sum(float(r["netProfit"]) for r in matches), exit=float(last["closeRate"]))


def results(trades, period):
    closed = [t for t in trades if t["status"] == "closed" and t["closed"].startswith(period)]
    wins = sum(t["net"] > 0 for t in closed)
    losses = sum(t["net"] < 0 for t in closed)
    amount = sum(t["net"] for t in closed)
    return f"{period} UTC · {len(closed)} closed · {wins}W {losses}L · ${amount:+.2f}"


def discord(text):
    import requests
    url = os.environ["DISCORD_WEBHOOK_URL"]
    validate_webhook_url(url)
    try:
        response = requests.post(url, json={"content": "**Wickless · eToro DEMO**\n" + text,
                                           "allowed_mentions": {"parse": []}},
                                 timeout=15, allow_redirects=False)
    except requests.RequestException:
        raise Failure("Discord unavailable") from None
    if response.status_code not in (200, 204):
        raise Failure("Discord delivery failed")


def notify(store, state):
    today = now().date()
    for t in state["trades"].values():
        label = ("BUY " if t["buy"] else "SELL ") + t["key"].upper()
        if "fill" in t and not t.get("entry_sent"):
            discord(f"{label} · filled {t['fill']} · {t['units']} units\n"
                    f"Stop {t['stop']} · target {t['target']} · planned risk "
                    f"${loss(t['key'], t['units'], t['entry'], t['stop']):.2f}\n"
                    f"Chart close {t['chart']} at {t['signal']} · fill {t['opened']}\n"
                    f"Bid / ask {t['bid']} / {t['ask']} · spread {t['ask']-t['bid']:.6f} · "
                    f"adverse slippage {t['slippage']:+.6f}")
            t["entry_sent"] = True
            save(store, state)
        if t.get("protection_warning") and not t.get("warned"):
            discord(f"{label} · verify demo protection levels. Further entries paused.")
            t["warned"] = True
            save(store, state)
        if t["status"] in ("closed", "rejected") and not t.get("exit_sent"):
            if t["status"] == "closed":
                result = "WIN" if t["net"] > 0 else "LOSS" if t["net"] < 0 else "FLAT"
                discord(f"{label} · {result} · net ${t['net']:+.2f} · exit {t['exit']} at {t['closed']}\n"
                        + results(state["trades"].values(), t["closed"][:10]) + "\n"
                        + results(state["trades"].values(), t["closed"][:7]))
            else:
                discord(f"{label} · demo entry not filled")
            t["exit_sent"] = True
            save(store, state)
    if state["day"] < today.isoformat():
        yesterday = (today - timedelta(days=1)).isoformat()
        if any(t.get("closed", "").startswith(yesterday) or t.get("opened", "").startswith(yesterday)
               or t["status"] in ("open", "pending") for t in state["trades"].values()) or today.day == 1:
            discord("Daily and monthly demo results\n" + results(state["trades"].values(), yesterday)
                    + "\n" + results(state["trades"].values(), yesterday[:7]))
        state["day"] = today.isoformat()
        save(store, state)

def sync(api, store, state):
    before = json.dumps(state)
    reconcile(api, state)
    if json.dumps(state) != before:
        save(store, state)
    notify(store, state)


def scan(api, store, state, execute):
    if execute:
        validate_webhook_url(os.environ["DISCORD_WEBHOOK_URL"])
        sync(api, store, state)
    rules = api.rules(IDS)
    portfolio = api.portfolio()
    busy = occupied(portfolio)
    charts = {}
    for key in IDS:
        try:
            charts[key] = api.chart(key)
        except (Failure, KeyError, ValueError):
            print(key, "eToro chart unavailable")
    quotes = api.quotes(IDS)
    current = now()
    candidates = []
    valid = []
    for key, chart in charts.items():
        if key not in quotes:
            continue
        age = (current - quotes[key][0]).total_seconds()
        if not 0 <= age <= 120 or chart[-1].timestamp > current or chart[-1].close_time <= current:
            continue
        valid.append(key)
        if (IDS[key] not in busy and IDS[key] in rules and setup(key, chart, quotes[key], current)
                and not any(t["key"] == key and t["status"] in ("pending", "open")
                            for t in state["trades"].values())):
            candidates.append(key)
    print("eToro M15 charts", len(charts), "current markets", sorted(valid),
          "fresh qualifying setups", len(candidates))
    if not charts or not quotes:
        raise Failure("No eToro data")
    if not valid and 7 <= current.hour < 19 and current.weekday() < 5 and (current.month, current.day) not in {(1,1),(12,25)}:
        raise Failure("All eToro markets stale in session")
    if not execute or not candidates:
        return
    cents = budget(state) // len(candidates)
    if not cents:
        return
    for key in candidates:
        portfolio = api.portfolio()
        if IDS[key] in occupied(portfolio):
            continue
        chart = api.chart(key)
        quote = api.quotes([key]).get(key)
        signal = setup(key, chart, quote, now()) if quote else None
        if signal is None:
            continue
        body = plan(signal, rules[IDS[key]], cents, float(portfolio["credit"]))
        if body:
            submit(api, store, state, signal, body, cents)
            sync(api, store, state)


def main():
    api, store = Feed(), Store()
    enabled = os.getenv("WICKLESS_DEMO") == "enabled"
    if sys.argv[1:] == ["--initialize"] and not enabled:
        if store.read(LEDGER) is None:
            save(store, {"version": 1, "day": now().date().isoformat(), "trades": {}})
    state = read(store)
    scan(api, store, state, enabled)
    print("eToro demo scan completed" if enabled else "Read-only scan completed")


if __name__ == "__main__":
    main()
