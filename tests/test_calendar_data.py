import base64
import gzip
import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from autoresearch import calendar_data as cal
from scripts import calendar_supplement as supplement, prepare_fxopen_2025 as fx
from wickless_bot import Bar


class CalendarDataTest(unittest.TestCase):
    def test_pinned_full_year_including_indicator_history(self):
        hashes = json.loads(Path(cal.__file__).with_name("calendar_2025.json").read_bytes())
        self.assertEqual(sorted(hashes["Exness"]), list(cal.FULL))
        self.assertEqual(sorted(hashes["Dukascopy"]), list(cal.COMMON))
        src = json.loads(Path(cal.__file__).with_name("dukascopy_2025.json").read_bytes())
        self.assertEqual(len(src["files"]), 13 * len(cal.COMMON))
        for pair in cal.COMMON:
            prefix = (pair[:3] + "_" + pair[3:] + "/").lower()
            for month in ["2024_12", *(f"2025_{i:02}" for i in range(1, 13))]:
                self.assertEqual(len(bytes.fromhex(src["files"][prefix + month + ".parquet"])), 32)

    def test_fxopen_prices_are_matched_and_cached_only_after_verification(self):
        self.assertEqual(sorted(cal.fxopen_hashes()), list(cal.FULL))
        t = datetime(2025, 1, 2, tzinfo=timezone.utc)
        bar = Bar(t, 1.1, 1.11, 1.09, 1.1)
        with self.assertRaises(ValueError):
            fx.pack("EURUSD", [bar], [])
        with self.assertRaisesRegex(ValueError, "Unpaired"):
            fx.pack("EURUSD", [bar], [Bar(t.replace(hour=3), 1.1, 1.11, 1.09, 1.1)])
        with self.assertRaisesRegex(ValueError, "Off-tick"):
            fx.pack("EURUSD", [bar], [Bar(t, 1.1, 1.11, 1.09, 1.100001)])
        digest = hashlib.sha256(fx.pack("EURUSD", [bar], [bar])).hexdigest()
        with tempfile.TemporaryDirectory() as tmp, patch.object(cal, "expected_days", return_value=set()), \
                patch.object(fx, "history", return_value=([bar], [bar])) as get:
            root = Path(tmp)
            with self.assertRaisesRegex(ValueError, "history changed"):
                fx.download(root, "EURUSD", "0"*64)
            self.assertFalse(cal.filename(root, "FXOpen", "EURUSD").exists())
            fx.download(root, "EURUSD", digest)
            fx.download(root, "EURUSD", digest)
            self.assertEqual(get.call_count, 2)
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                fx.download(root, "EURUSD", "0"*64)

    def test_no_partial_or_modified_supplement_can_enter_a_seven_pair_comparison(self):
        self.assertEqual(set(cal.MINUTE_HASHES), set(cal.FULL) - set(cal.COMMON))
        inputs = dict.fromkeys(supplement.PARTS, base64.b64encode(b"bad").decode())
        for workflow in ("autoresearch", "autoresearch-nightly"):
            path = Path(cal.__file__).parents[1] / ".github" / "workflows" / f"{workflow}.yml"
            body = path.read_text(encoding="utf8")
            for name in inputs:
                self.assertIn("secrets." + name, body)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "Incorrect"):
                supplement.restore(Path(tmp), inputs)
            inputs.pop(supplement.PARTS[0])
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                supplement.restore(Path(tmp), inputs)
            self.assertFalse(list(Path(tmp).iterdir()))

    def test_invalid_prices_missing_days_and_cache_corruption_fail_closed(self):
        now = int(datetime(2025, 1, 2, tzinfo=timezone.utc).timestamp())
        raw = cal.RECORD.pack(now, 120000, 120010, 119990, 120000, 120001, 120011, 119991, 120001)
        with self.assertRaisesRegex(ValueError, "coverage"):
            cal.decode(raw, "EURUSD")
        with self.assertRaisesRegex(ValueError, "timestamp"):
            cal.decode(raw + raw, "EURUSD")
        with self.assertRaisesRegex(ValueError, "crossed"):
            cal.decode(cal.RECORD.pack(now, *([9] * 4 + [7] * 4)), "EURUSD")
        with self.assertRaisesRegex(ValueError, "invalid candle"):
            cal.decode(cal.RECORD.pack(now, 5, 1, 2, 4, 7, 7, 7, 7), "EURUSD")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            file = cal.filename(root, "Exness", "EURUSD")
            file.parent.mkdir()
            file.write_bytes(gzip.compress(raw))
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                cal.read(root, "Exness", "EURUSD", "1" * 64)
            with patch.object(cal, "expected_days", return_value=set()):
                bid, ask = cal.read(root, "Exness", "EURUSD", hashlib.sha256(raw).hexdigest())
            self.assertAlmostEqual(bid[0].open, 1.2)
            self.assertAlmostEqual(ask[0].high, 1.20011)
            self.assertEqual(bid[0].timestamp, ask[0].timestamp)
