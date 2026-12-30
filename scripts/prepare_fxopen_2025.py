"""Build and verify the immutable FXOpen side of the calendar-year study."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from autoresearch import calendar_data as cal
from fxopen_feed import history
from wickless_bot import INSTRUMENTS


def pack(pair, bids, asks):
    """Encode both quotes on the existing instrument grid. Never round off-grid quotes."""
    scale = cal.scale(pair)
    output = bytearray()
    for bid, ask in zip(bids, asks, strict=True):
        stamp = bid.timestamp.timestamp()
        if bid.timestamp != ask.timestamp or not stamp.is_integer():
            raise ValueError(f"Unpaired FXOpen {pair} timestamps")
        prices = []
        for bar in (bid, ask):
            for value in (bar.open, bar.high, bar.low, bar.close):
                ticks = round(value * scale)
                if not math.isclose(ticks / scale, value, rel_tol=0, abs_tol=1e-10):
                    raise ValueError(f"Off-tick FXOpen {pair} price")
                prices.append(ticks)
        output.extend(cal.RECORD.pack(int(stamp), *prices))
    return bytes(output)


def download(root, pair, digest):
    path = cal.filename(root, "FXOpen", pair)
    if not path.exists():
        start, end = (datetime.combine(d, datetime.min.time(), tzinfo=timezone.utc)
                      for d in (cal.START, cal.END))
        for attempt in range(3):
            try:
                quotes = history(INSTRUMENTS[pair.lower()], start, end)
                break
            except RuntimeError:
                if attempt == 2:
                    raise
                time.sleep(15 * (attempt + 1))
        raw = pack(pair, *quotes)
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError(f"FXOpen {pair} history changed, review before updating the manifest")
        cal.decode(raw, pair)
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(gzip.compress(raw, compresslevel=5, mtime=0))
    bids, _ = cal.read(root, "FXOpen", pair, digest)
    print(f"Verified FXOpen {pair} · {len(bids)} paired M15 candles including warm-up", flush=True)


def prepare(root):
    with ThreadPoolExecutor(max_workers=3) as pool:
        work = [pool.submit(download, root, pair, digest)
                for pair, digest in cal.fxopen_hashes().items()]
        for job in work:
            job.result()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    prepare(parser.parse_args().data_root)
