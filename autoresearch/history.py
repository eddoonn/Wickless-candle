"""Lossless research archives and single-writer ledger access."""

from __future__ import annotations

import gzip
import io
import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

LIMIT = 40 * 1024 * 1024
LOGS = ("results.jsonl", "attempts.log")
_cache = ContextVar("research_ledger", default=None)


def cache_for(path):
    active = _cache.get()
    return active if active and active["path"] == path.resolve() else None


@contextmanager
def writer(path, rows, digest):
    """The Actions concurrency lock excludes other writers. Recheck disk on exit."""
    token = _cache.set({"path": path.resolve(), "rows": rows, "digest": digest})
    try:
        yield
    finally:
        _cache.reset(token)


def store(path: Path, payload: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
    with path.open("xb") as file:
        file.write(gzip.compress(data, compresslevel=6, mtime=0))
    if load(path) != payload:
        raise RuntimeError(f"Cannot verify research archive {path}")


def load(path: Path):
    with gzip.open(path, "rt", encoding="utf8") as file:
        return json.load(file)


def segments(root):
    files = sorted((root / "runs" / "history").glob("*.json.gz"))
    for index, file in enumerate(files, 1):
        if file.name != f"{index:08d}.json.gz":
            raise ValueError("Missing or out-of-order log segment")
    return files


def lines(path: Path):
    if path.name in LOGS:
        for file in segments(path.parent):
            yield from io.StringIO(load(file)[path.name], newline="")
    if path.exists():
        with path.open(encoding="utf8", newline="") as file:
            yield from file


def rotate(root: Path, limit=LIMIT):
    """Close both logs at the same record boundary in the unpublished worktree."""
    if not any((root / name).exists() and (root / name).stat().st_size >= limit for name in LOGS):
        return
    index = len(segments(root)) + 1
    payload = {name: (root / name).read_bytes().decode("utf8") for name in LOGS}
    store(root / "runs" / "history" / f"{index:08d}.json.gz", payload)
    for name in LOGS:
        (root / name).write_bytes(b"")
