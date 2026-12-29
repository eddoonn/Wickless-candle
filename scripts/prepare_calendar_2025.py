"""Build a reusable, non-executable 2025 replay cache on a cold Actions runner."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from autoresearch import calendar_data as cal
from autoresearch import exness_history as ex

TICKS = "https://huggingface.co/datasets/expected-value/dukascopy-ticks/resolve"
SOURCES = Path(__file__).resolve().parents[1] / "autoresearch" / "dukascopy_2025.json"
COLUMNS = [f"{side}_{field}" for side in ("bid", "ask") for field in ("open", "high", "low", "close")]


def parquet(path, revision, name, digest):
    if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == digest:
        return
    for attempt in range(3):
        try:
            with urllib.request.urlopen(f"{TICKS}/{revision}/{name}", timeout=120) as response:
                data = response.read()
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f"Unverified tick archive {name}")
            path.write_bytes(data)
            return
        except OSError:
            if attempt == 2:
                raise
            time.sleep(4 * (attempt + 1))


def dukascopy(pair, month, folder, source):
    import pandas as pd

    symbol = f"{pair[:3]}_{pair[3:]}".lower()
    name = f"{symbol}/{month:%Y_%m}.parquet"
    path = folder / name.replace("/", "-")
    parquet(path, source["revision"], name, source["files"][name])
    ticks = pd.read_parquet(path, columns=["bid", "ask"], engine="pyarrow")
    if (ticks.empty or not ticks.index.is_monotonic_increasing or ticks.index.tz is not None
            or ticks.index.min().date() < month or ticks.index.max().date() >= ex.next_month(month)
            or not ((ticks.bid > 0) & (ticks.ask >= ticks.bid)).all()):
        raise ValueError(f"Invalid {pair} tick history for {month}")
    data = ticks.groupby(ticks.index.floor("min"), sort=False).ohlc()
    data.columns = COLUMNS
    wd, hr = data.index.weekday, data.index.hour
    return data[(wd < 4) | ((wd == 4) & (hr < 21)) | ((wd == 6) & (hr >= 21))]


def exness(pair, month, folder):
    import pandas as pd

    path = ex.fetch(pair, month, ex.next_month(month), folder, None)
    frame = pd.read_csv(path, names=["timestamp", *COLUMNS], index_col=0)
    frame.index = pd.to_datetime(frame.index, utc=True).tz_localize(None)
    return frame


def pack(frame, pair):
    """Match evaluator._resample_m15, rejecting every bucket missing even one minute."""
    import numpy as np

    times = frame.index
    ticks = frame[COLUMNS].to_numpy() * cal.scale(pair)
    if (not times.is_unique or not times.is_monotonic_increasing or not times.equals(times.floor("min"))
            or not np.isfinite(ticks).all() or (np.abs(ticks - ticks.round()) > 1e-6).any()
            or (ticks[:, :4] > ticks[:, 4:]).any() or (ticks <= 0).any()):
        raise ValueError(f"Invalid minute prices or timestamps for {pair}")
    grouped = frame.groupby(times.floor("15min"), sort=False)
    bars = grouped.agg(dict(zip(COLUMNS, ["first", "max", "min", "last"] * 2)))
    bars = bars.loc[grouped.size() == 15]
    records = np.column_stack((bars.index.to_numpy(dtype="datetime64[s]").astype("int64"),
                               (bars[COLUMNS].to_numpy() * cal.scale(pair)).round()))
    return records.astype(">u4").tobytes()


def prepare(root, cache):
    import pandas as pd

    cache.mkdir(exist_ok=True, parents=True)
    (root / cal.DIRECTORY).mkdir(exist_ok=True, parents=True)
    source = json.loads(SOURCES.read_bytes())

    def one(task):
        feed, pair = task
        dest = cal.filename(root, feed, pair)
        if dest.exists():
            cal.decode(gzip.decompress(dest.read_bytes()), pair)
            return
        months = ex.months(cal.START, cal.END)
        frames = [exness(pair, m, cache) if feed == "Exness" else dukascopy(pair, m, cache, source)
                  for m in months]
        raw = pack(pd.concat(frames), pair)
        bids, _ = cal.decode(raw, pair)
        dest.write_bytes(gzip.compress(raw, compresslevel=5, mtime=0))
        print(f"{feed} {pair} · {len(bids)} complete bid/ask bars", flush=True)

    tasks = [("Dukascopy", p) for p in cal.COMMON] + [("Exness", p) for p in cal.FULL]
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(one, tasks))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    if not args.verify_only:
        prepare(args.data_root, args.cache)
    print(json.dumps(cal.manifest(args.data_root), sort_keys=True, indent=2))
