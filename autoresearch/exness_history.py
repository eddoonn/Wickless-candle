"""Build paired UTC minute archives from the broker's monthly tick ZIPs."""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import math
import shutil
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryFile
from zipfile import ZipFile

from wickless_bot import INSTRUMENTS

HEADER = b"timestamp_utc,bid_open,bid_high,bid_low,bid_close,ask_open,ask_high,ask_low,ask_close\n"
SOURCE = "https://ticks.ex2archive.com/ticks"


def next_month(month: date) -> date:
    return (month.replace(day=28) + timedelta(days=4)).replace(day=1)


def months(start: date, end: date):
    while start < end:
        yield start
        start = next_month(start)


def minute_rows(stream, pair: str, month: date):
    reader = csv.reader(stream)
    if next(reader, None) != ["Exness", "Symbol", "Timestamp", "Bid", "Ask"]:
        raise ValueError("Unexpected Exness columns")
    previous = minute = ""
    prefix = month.strftime("%Y-%m-")
    for _, symbol, stamp, bid, ask in reader:
        b, a = float(bid), float(ask)
        if not (symbol == pair and stamp.startswith(prefix) and stamp.endswith("Z")
                and stamp >= previous and 0 < b <= a and math.isfinite(a)):
            raise ValueError(f"Invalid or out-of-order {pair} tick at {stamp}")
        previous = stamp
        if stamp[:16] != minute:
            if minute:
                yield (minute, *prices)
            minute = stamp[:16]
            prices = [b, b, b, b, a, a, a, a]
        else:
            if b > prices[1]:
                prices[1] = b
            if b < prices[2]:
                prices[2] = b
            prices[3] = b
            if a > prices[5]:
                prices[5] = a
            if a < prices[6]:
                prices[6] = a
            prices[7] = a
    if minute:
        yield (minute, *prices)


def expected_days(start: date, end: date) -> set[date]:
    return {d for i in range((end - start).days) if (d := start + timedelta(days=i)).weekday() < 5
            and (d.month, d.day) not in {(1, 1), (12, 25)}}


def quoted_prices(prices, decimals):
    # Some monthly files serialize a quote like 1.15376 as 1.1537600000000001.
    # Remove only floating-point noise, never genuine off-tick prices.
    clean = [round(price, decimals) for price in prices]
    if any(abs(price - value) > 1e-10 for price, value in zip(prices, clean)):
        raise ValueError("Exness price does not match instrument precision")
    return clean


def convert(archive, target: Path, pair: str, start: date, end: date) -> None:
    """Cache only verified, nonempty minutes. Never forward fill idle quotes."""
    tmp = target.with_suffix(".partial")
    days = set()
    count = 0
    decimals = INSTRUMENTS[pair.lower()].price_decimals
    with ZipFile(archive) as z, z.open(f"Exness_{pair}_{start:%Y_%m}.csv") as raw:
        with io.TextIOWrapper(raw, encoding="utf-8-sig") as ticks, gzip.open(
            tmp, "wt", encoding="ascii", newline="", compresslevel=3
        ) as out:
            writer = csv.writer(out, lineterminator="\n")
            for minute, *prices in minute_rows(ticks, pair, start):
                stamp = datetime.fromisoformat(minute)
                if stamp.date() >= end:
                    continue
                count += 1
                days.add(stamp.date())
                writer.writerow([stamp.strftime("%Y-%m-%dT%H:%M:00+00:00"), *quoted_prices(prices, decimals)])
    required = expected_days(start, end)
    if not days or required - days or count < 1050 * len(required):
        raise ValueError(f"Incomplete {pair} archive for {start:%Y-%m}: {count} minutes, missing {sorted(required - days)}")
    tmp.replace(target)


def fetch(pair: str, month: date, end: date, folder: Path, archives: Path | None) -> Path:
    name = f"Exness_{pair}_{month:%Y_%m}"
    suffix = "" if end == next_month(month) else f"-before-{end.isoformat()}"
    target = folder / (name + suffix + ".csv.gz")
    if target.is_file():
        return target
    if archives:
        convert(archives / (name + ".zip"), target, pair, month, end)
        return target
    url = f"{SOURCE}/{pair}/{month:%Y/%m}/{name}.zip"
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "wickless-autoresearch/1"})
            with TemporaryFile() as archive:
                with urllib.request.urlopen(request, timeout=90) as response:
                    if response.status != 200:
                        raise ValueError(f"Unexpected HTTP status {response.status} for {url}")
                    shutil.copyfileobj(response, archive)
                convert(archive, target, pair, month, end)
            return target
        except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
            if attempt == 2 or isinstance(error, urllib.error.HTTPError) and error.code < 500:
                raise
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(url)


def build(pairs, start, end, cache: Path, output: Path, archives: Path | None = None):
    """Join monthly files into evaluator inputs. Hash canonical rows, independent of gzip metadata."""
    cache.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)

    def prepare(pair):
        digest = hashlib.sha256()
        path = output / f"{pair}_M1_BIDASK_Exness.csv.gz"
        with path.open("wb") as raw, gzip.GzipFile(
            filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=3
        ) as dest:
            dest.write(HEADER)
            for month in months(start, end):
                until = min(end, next_month(month))
                if not expected_days(month, until):
                    continue
                # A partial archive must never be mistaken for a completed month.
                folder = cache if until == next_month(month) else output / "partial"
                folder.mkdir(exist_ok=True)
                part = fetch(pair, month, until, folder, archives)
                with gzip.open(part, "rb") as source:
                    while chunk := source.read(1 << 20):
                        digest.update(chunk)
                        dest.write(chunk)
        print(f"{pair} {start} to {end} exclusive: {digest.hexdigest()[:12]}", flush=True)
        return pair, digest.hexdigest()

    with ThreadPoolExecutor(max_workers=3) as pool:
        return dict(pool.map(prepare, pairs))
