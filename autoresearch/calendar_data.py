"""Verified, complete 15-minute bid/ask bars for the three-feed 2025 replay."""
from __future__ import annotations

import gzip
import hashlib
import json
import struct
from datetime import date, datetime, timezone
from pathlib import Path

from autoresearch.exness_history import expected_days
from wickless_bot import Bar, FOREX_MAJORS, INSTRUMENTS

START = date(2024, 12, 1)  # Indicator context only.
END = date(2026, 1, 1)
BASE_FEEDS = ("Exness", "Dukascopy")
FEEDS = (*BASE_FEEDS, "FXOpen")
FULL = tuple(sorted(k.upper() for k in FOREX_MAJORS))
EXTRA = ("USDCAD", "USDCHF")
MINUTE_HASHES = {
    "USDCAD": "b68a5d8851975bbe6eace2d5ca11e3b1997d781d51a3a510cf12af703051239e",
    "USDCHF": "988540b270f9eba3a1a008447301c4303eb386a50967f24499f01c6c4d3a887f",
}
COMMON = tuple(p for p in FULL if p not in EXTRA)
DIRECTORY = "calendar-2025"
RECORD = struct.Struct(">9I")  # UTC seconds, bid OHLC, ask OHLC in instrument ticks.


def filename(root: Path, feed: str, pair: str) -> Path:
    return root / DIRECTORY / f"{feed}-{pair}.bin.gz"


def scale(pair: str) -> int:
    return 10 ** INSTRUMENTS[pair.lower()].price_decimals


def decode(raw, pair):
    divisor = scale(pair)
    bid, ask, days = [], [], set()
    previous = 0
    for stamp, *prices in RECORD.iter_unpack(raw):
        instant = datetime.fromtimestamp(stamp, timezone.utc)
        if stamp <= previous or stamp % 900 or not START <= instant.date() < END:
            raise ValueError(f"{pair} invalid 2025 candle timestamp {instant}")
        previous = stamp
        days.add(instant.date())
        if any(b > a for b, a in zip(prices[:4], prices[4:])):
            raise ValueError(f"{pair} crossed bid/ask {instant}")
        for bars, (o, h, l, c) in ((bid, prices[:4]), (ask, prices[4:])):
            if not 0 < l <= min(o, c) <= max(o, c) <= h:
                raise ValueError(f"{pair} invalid candle {instant}")
            bars.append(Bar(instant, o/divisor, h/divisor, l/divisor, c/divisor))
    required = expected_days(START, END)
    if required - days or len(bid) < 75 * len(required):
        raise ValueError(f"{pair} incomplete 2025 coverage, missing {sorted(required - days)}")
    return bid, ask


def read(root: Path, feed: str, pair: str, digest: str):
    raw = gzip.decompress(filename(root, feed, pair).read_bytes())
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f"{feed} {pair} calendar data hash mismatch")
    return decode(raw, pair)


def pinned_hashes():
    """Derive the expected policy without needing a worker's private files."""
    hashes = json.loads(Path(__file__).with_name("calendar_2025.json").read_bytes())
    for feed in BASE_FEEDS:
        pairs = FULL if feed == "Exness" else COMMON
        if sorted(hashes[feed]) != list(pairs):
            raise ValueError(f"Incorrect 2025 pair universe for {feed}")
    return hashes


def manifest(root: Path):
    # Never let a broken or partial cache silently shrink the comparison.
    hashes = pinned_hashes()
    for feed in BASE_FEEDS:
        for pair, digest in hashes[feed].items():
            read(root, feed, pair, digest)
    return hashes


def fxopen_hashes():
    hashes = json.loads(Path(__file__).with_name("fxopen_2025.json").read_bytes())
    if sorted(hashes) != list(FULL) or any(len(bytes.fromhex(h)) != 32 for h in hashes.values()):
        raise ValueError("Incorrect FXOpen 2025 manifest")
    return hashes


def full_manifest(root: Path):
    hashes = manifest(root)
    for pair, digest in MINUTE_HASHES.items():
        read(root, "Dukascopy", pair, digest)
        hashes["Dukascopy"][pair] = digest
    hashes["FXOpen"] = fxopen_hashes()
    for pair, digest in hashes["FXOpen"].items():
        read(root, "FXOpen", pair, digest)
    return hashes
