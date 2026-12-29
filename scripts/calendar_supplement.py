"""Restore verified USDCAD and USDCHF bars from private Actions inputs.

The two retained archives are derived from Dukascopy daily BID/ASK minute
candles. Only compressed 15-minute bars go to the runner. No prices in Git.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import lzma
import os
from pathlib import Path

from autoresearch import calendar_data as cal

# Actions limits each secret to 48 KiB. Check the complete payload before decompressing.
PARTS = tuple(f"WICKLESS_DUKA_2025_{i:02d}" for i in range(1, 13))
PAYLOAD_SHA256 = "0ebfe2cab7f976aeb13a4e4eaf14d69edeb2adaf1e5155351ecd130e03fd90a8"


def archive(root):
    """Reproduce the private transport from verified, packed candles."""
    blocks = []
    for pair, digest in cal.MINUTE_HASHES.items():
        cal.read(root, "Dukascopy", pair, digest)
        blocks.append(gzip.decompress(cal.filename(root, "Dukascopy", pair).read_bytes()))
    filters = [{"id": lzma.FILTER_DELTA, "dist": cal.RECORD.size},
               {"id": lzma.FILTER_LZMA2, "preset": 8}]
    data = lzma.compress(b"".join(blocks), filters=filters)
    encoded = base64.b64encode(data).decode("ascii")
    width = (len(encoded) + len(PARTS) - 1) // len(PARTS)
    if width > 48 * 1024:
        raise ValueError("Calendar supplement exceeds the reserved Actions inputs")
    return {key: encoded[i*width:(i+1)*width] for i, key in enumerate(PARTS)}


def restore(root, inputs):
    if not all(inputs.get(key) for key in PARTS):
        raise ValueError("Incomplete Dukascopy 2025 supplement")
    data = base64.b64decode("".join(inputs[key] for key in PARTS), validate=True)
    if hashlib.sha256(data).hexdigest() != PAYLOAD_SHA256:
        raise ValueError("Incorrect Dukascopy 2025 supplement")
    raw = lzma.decompress(data)
    boundary = 26160 * cal.RECORD.size  # USDCAD candle count
    for pair, block in zip(cal.EXTRA, (raw[:boundary], raw[boundary:]), strict=True):
        if hashlib.sha256(block).hexdigest() != cal.MINUTE_HASHES[pair]:
            raise ValueError(f"Incorrect 2025 history for {pair}")
        bid, _ = cal.decode(block, pair)
        path = cal.filename(root, "Dukascopy", pair)
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(gzip.compress(block, compresslevel=5, mtime=0))
        print(f"Verified {pair} · {len(bid)} complete bars")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    root = parser.parse_args().data_root
    restore(root, os.environ)
    cal.full_manifest(root)
