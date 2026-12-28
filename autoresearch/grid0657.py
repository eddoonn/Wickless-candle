"""Research-only controls for the grid-0657 signal-close study."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta
from itertools import combinations, product

import no_wick_research as engine
from no_wick_research import trend_series
from production_session import (
    LONDON, LONDON_END, LONDON_START, NEW_YORK, NEW_YORK_END, NEW_YORK_START,
)

PROFILE = "grid-0657-v1"
ANCHOR = {"ema_slope_lookback": 6, "tolerance_ticks": 0.5}
SEED = {"research_track": "grid-0657", **ANCHOR}
AXES = (
    ("reward_risk", (1.0, 1.25, 1.5, 2.5, 3.0)),
    ("stop_mode", ("confirmed_pivot",)),
    ("stop_buffer_ticks", (3, 5)),
    ("confirm_tf", ("h1", "h4")),
    ("session_filter", ("london", "new_york")),
    ("volatility_filter", ("high", "low")),
    ("min_efficiency", (0.20, 0.35)),
    ("exit_rule", ("breakeven", "half", "half_be")),
)
INITIAL_COUNT = 1 + sum(len(values) for _, values in AXES)

# Freeze the follow-up around the highest net R in the original 822 search
# reports. Do not read reserved prices, forward results or later leaderboard rows.
CENTRE = {**SEED, "stop_buffer_ticks": 3, "session_filter": "london", "min_efficiency": 0.20}
REFINEMENTS = {
    "ema_slope_lookback": (6, 5, 7),
    "min_efficiency": (0.20, 0.15, 0.25, 0.10, 0.30, 0.05),
    "stop_buffer_ticks": (3, 2, 4, 1, 5),
    "session_filter": ("london", "union", "new_york"),
    "reward_risk": (2.0, 1.75, 2.25, 1.5, 2.5, 1.25, 2.75, 1.0, 3.0),
    "exit_rule": ("fixed", "breakeven", "half", "half_be"),
}


def study_parameters():
    """Freeze the control, then every single change, then pairs and triples."""
    yield dict(SEED)
    for width in (1, 2, 3):
        for group in combinations(AXES, width):
            keys, choices = zip(*group)
            for values in product(*choices):
                params = dict(zip(keys, values))
                if params.get("reward_risk") == 1 and "exit_rule" in params:
                    continue  # the first scale-out would coincide with the final target
                yield {**SEED, **params}


def refinements():
    """Emit unseen, canonical settings and their number of changes from g0657-0666."""
    seen = {frozenset(p.items()) for p in study_parameters()}
    defaults = ResearchConfig()
    for values in product(*REFINEMENTS.values()):
        changes = dict(zip(REFINEMENTS, values))
        if changes["reward_risk"] == 1 and changes["exit_rule"] != "fixed":
            continue
        # The original grid represents default settings by omitting the key.
        params = {**SEED, **{k: v for k, v in changes.items()
                             if k in SEED or v != getattr(defaults, k)}}
        signature = frozenset(params.items())
        if signature in seen:
            continue
        seen.add(signature)
        distance = sum(v != CENTRE.get(k, getattr(defaults, k)) for k, v in changes.items())
        yield params, distance


@dataclass(frozen=True)
class ResearchConfig(engine.NoWickConfig):
    research_track: str = "original"
    confirm_tf: str = "off"
    session_filter: str = "union"
    volatility_filter: str = "off"
    min_efficiency: float = 0.0
    exit_rule: str = "fixed"


@dataclass(frozen=True)
class ManagedTrade(engine.NoWickTrade):
    trigger_time_utc: str | None
    partial_price: float | None
    final_price: float


def higher_trends(bars, hours, length, slope):
    """Use complete UTC groups of M15 bars, indexed by the actual HTF close."""
    width = 4 * hours
    duration = timedelta(hours=hours)
    grouped = []
    for i, bar in enumerate(bars):
        stamp = bar.timestamp
        if stamp.minute or stamp.hour % hours or i + width > len(bars):
            continue
        # Input is a strictly increasing series on a 15-minute grid.
        if bars[i + width - 1].close_time != stamp + duration:
            continue
        window = bars[i:i + width]
        grouped.append(engine.Bar(stamp, bar.open, max(b.high for b in window),
                                  min(b.low for b in window), window[-1].close))
    if not grouped:
        return {}
    trends = trend_series(grouped, filter_name="ema_slope", ema_length=length,
                          slope_lookback=slope)
    return {bar.timestamp + duration: trend for bar, trend in zip(grouped, trends)}


class Study:
    """One instance per pair and fold. Managed positions never overlap."""

    def __init__(self, config):
        self.config = config
        self.managed = config.exit_rule != "fixed"
        self.trigger = None

    def prepare(self, bars, atr):
        self.bars = bars
        self.atr = atr
        c = self.config
        self.hours = {"off": 0, "h1": 1, "h4": 4}[c.confirm_tf]
        if self.hours:
            self.trends = higher_trends(bars, self.hours, c.ema_length, c.ema_slope_lookback)

    def allows(self, index, bar, direction):
        c = self.config
        if c.session_filter == "london":
            if not LONDON_START <= bar.timestamp.astimezone(LONDON).time() < LONDON_END:
                return False
        if c.session_filter == "new_york":
            if not NEW_YORK_START <= bar.timestamp.astimezone(NEW_YORK).time() < NEW_YORK_END:
                return False
        if self.hours:
            close = bar.close_time
            boundary = close.replace(hour=close.hour - close.hour % self.hours, minute=0)
            if self.trends.get(boundary) != direction:
                return False
        if c.volatility_filter != "off":
            # Compare the last pre-signal ATR to the preceding 96 readings.
            if index < 96 + c.atr_period + 1:
                return False
            mean = sum(self.atr[index - 97:index - 1]) / 96
            if mean <= 0:
                return False
            ratio = self.atr[index - 1] / mean
            if c.volatility_filter == "high" and ratio < 1.20:
                return False
            if c.volatility_filter == "low" and ratio > 0.80:
                return False
        if c.min_efficiency:
            if index < 13:
                return False
            closes = [b.close for b in self.bars[index - 13:index]]
            path = sum(abs(b - a) for a, b in zip(closes, closes[1:]))
            if not path or abs(closes[-1] - closes[0]) / path < c.min_efficiency:
                return False
        return True

    def exit(self, order, entry_time, bid, ask):
        rule = self.config.exit_rule
        move_stop = rule in ("breakeven", "half_be")
        take_half = rule in ("half", "half_be")
        # A stop change is effective from the NEXT candle. Do not guess a
        # favourable intrabar path when the active stop and a target both hit.
        moved = move_stop and self.trigger is not None
        active = replace(order, stop=order.entry) if moved else order
        stop, target = engine._exit_flags(active, bid, ask)
        buy = order.side == "BUY"
        one_r = order.entry + (order.risk if buy else -order.risk)
        hit_one = bid.high >= one_r if buy else ask.low <= one_r
        first = self.trigger is None and hit_one
        ambiguous = stop and (target or (first and take_half))
        if first and not stop:
            self.trigger = bid.timestamp.isoformat()
        if not (stop or target):
            return None, False
        final = active.stop if stop else order.target
        reason = ("BREAKEVEN" if moved else "STOP") if stop else "TARGET"
        partial = one_r if take_half and self.trigger is not None else None
        # One trade, with a size-weighted exit and one round trip of slippage.
        price = final if partial is None else (partial + final) / 2
        if partial is not None:
            reason = "HALF_THEN_" + reason
        if ambiguous:
            reason += "_AMBIGUOUS"
        trade = engine._close_trade(order, entry_time=entry_time, exit_time=bid.timestamp,
                                    exit_price=price, reason=reason, config=self.config)
        result = ManagedTrade(**vars(trade), trigger_time_utc=self.trigger,
                              partial_price=partial, final_price=final)
        self.trigger = None
        return result, ambiguous


def backtest(bids, *, ask_bars, config, start, end):
    study = Study(config) if config.research_track == "grid-0657" else None
    return engine.run_no_wick_backtest(bids, ask_bars=ask_bars, config=config,
                                       start=start, end=end, research=study)
