"""Import actual paired eToro M15 history. Never substitute chart bars or inferred spreads."""
from datetime import datetime, time, timedelta
import gzip
import hashlib
import json
import os
from pathlib import Path

from autoresearch import calendar_data as cal
from etoro_feed import Failure, Feed, UTC
from etoro_store import Store

ROOT = Path(".runtime-data/etoro")
FEED = "eToro"


def packed(pair, bids, asks):
    scale = cal.scale(pair)
    if bids.keys() != asks.keys():
        raise ValueError(f"{pair} unpaired eToro history")
    raw = bytearray()
    for stamp in sorted(bids):
        fields = []
        for b in (bids[stamp], asks[stamp]):
            for v in (b.open, b.high, b.low, b.close):
                if abs(round(v * scale) - v * scale) > 1e-6:
                    raise ValueError(f"{pair} unexpected eToro precision")
                fields.append(round(v * scale))
        raw.extend(cal.RECORD.pack(int(stamp.timestamp()), *fields))
    return bytes(raw)


def fetch(feed, pair):
    start, end = (datetime.combine(d, time(), UTC) for d in (cal.START, cal.END))
    raw = bytearray()
    while start < end:
        stop = min(start + timedelta(days=10), end)  # <= 960 bars on each side
        sides = [feed.history(pair.lower(), start, stop, side) for side in ("bid", "ask")]
        raw.extend(packed(pair, *sides))
        start = stop
    return bytes(raw)


def validate(raw, pair):
    bids, _ = cal.decode(raw, pair)
    counts = [0] * 12
    for b in bids:
        if b.timestamp.year == 2025:
            counts[b.timestamp.month - 1] += 1
    for month, n in enumerate(counts, 1):
        start = cal.END.replace(year=2025, month=month)
        end = cal.END if month == 12 else start.replace(month=month + 1)
        if n < 85 * len(cal.expected_days(start, end)):
            raise ValueError(f"{pair} sparse eToro month {month}")
    return {"sha256": hashlib.sha256(raw).hexdigest(), "paired_bars_by_month": counts}


def prepare(store, feed):
    manifest = {}
    for pair in cal.FULL:
        name = "calendar-2025-v1-" + pair.lower()
        data = store.read(name)
        raw = gzip.decompress(data) if data else fetch(feed, pair)
        manifest[pair] = validate(raw, pair)
        if data is None:
            data = gzip.compress(raw, mtime=0)
            store.write(name, data)
        path = cal.filename(ROOT, FEED, pair)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        print(pair, manifest[pair])
    (ROOT / "manifest.json").write_text(json.dumps(manifest, sort_keys=True))


def main():
    try:
        prepare(Store(), Feed())
    except Failure as exc:
        if not os.getenv("GITHUB_OUTPUT") or str(exc) not in {
                "eToro HTTP 503", "eToro HTTP 502", "eToro HTTP 504", "eToro HTTP 429"}:
            raise
        msg = f"Waiting for eToro paired history ({exc}). No experiments run. Automatic hourly retry."
        print("::warning::" + msg)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf8") as stream:
            print("waiting=true", file=stream)
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf8") as stream:
            print(msg, file=stream)
        return
    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf8") as stream:
            print("ready=true", file=stream)


if __name__ == "__main__":
    main()
