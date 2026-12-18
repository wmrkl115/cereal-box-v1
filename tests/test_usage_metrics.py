#!/usr/bin/env python3
"""Unit tests for usage_metrics (token usage, cost estimates, usage rate).

Run from the project root:

    python3 -m unittest tests.test_usage_metrics -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import usage_metrics  # noqa: E402
from usage_metrics import (  # noqa: E402
    UsageRecord,
    UsageTracker,
    dsh_recorded_totals,
    find_session_file,
    format_cost,
    format_rate,
    is_peak_time,
    load_pricing,
    parse_session_lines,
    read_session_file,
    summarise_records,
)

PEAK_TS = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc).timestamp()  # Friday 08:00 UTC
OFFPEAK_TS = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc).timestamp()  # Friday 12:00 UTC
WEEKEND_TS = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc).timestamp()  # Saturday 08:00 UTC

TEST_PRICING = {
    "test-model": {
        "input": (1.0, 2.0),
        "cache_read": (0.5, 1.0),
        "output": (4.0, 8.0),
    }
}


def _record(model: str = "test-model", ts: float = PEAK_TS, **tokens: int) -> UsageRecord:
    return UsageRecord(
        session_id="session-test",
        provider="test-provider",
        model=model,
        input_tokens=tokens.get("input", 0),
        cache_read_tokens=tokens.get("cache_read", 0),
        cache_write_tokens=tokens.get("cache_write", 0),
        output_tokens=tokens.get("output", 0),
        timestamp=ts,
    )


def _jsonl(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")


class PricingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = os.environ.pop("CEREALBOX_PRICING", None)

    def tearDown(self) -> None:
        if self._saved_env is not None:
            os.environ["CEREALBOX_PRICING"] = self._saved_env
        else:
            os.environ.pop("CEREALBOX_PRICING", None)

    def test_peak_windows(self) -> None:
        self.assertTrue(is_peak_time(PEAK_TS))
        self.assertFalse(is_peak_time(OFFPEAK_TS))
        self.assertFalse(is_peak_time(WEEKEND_TS))
        self.assertTrue(is_peak_time(None))  # unknown -> conservative peak

    def test_cost_uses_peak_and_offpeak_rates(self) -> None:
        million = 1_000_000
        peak = _record(ts=PEAK_TS, input=million, cache_read=million, cache_write=million, output=million)
        offpeak = _record(ts=OFFPEAK_TS, input=million, cache_read=million, cache_write=million, output=million)
        self.assertAlmostEqual(usage_metrics.record_cost(peak, TEST_PRICING), 13.0)
        self.assertAlmostEqual(usage_metrics.record_cost(offpeak, TEST_PRICING), 6.5)
        snapshot = summarise_records([peak, offpeak], pricing=TEST_PRICING, now=OFFPEAK_TS + 3600)
        self.assertAlmostEqual(snapshot.total_cost, 19.5)
        self.assertEqual(snapshot.total_tokens, 8 * million)

    def test_env_override(self) -> None:
        os.environ["CEREALBOX_PRICING"] = json.dumps(
            {"test-model": {"input": 1.0, "cache_read": 0.0, "output": 0.0}}
        )
        pricing = load_pricing()
        record = _record(ts=PEAK_TS, input=1_000_000)
        self.assertAlmostEqual(usage_metrics.record_cost(record, pricing), 1.0)

    def test_unknown_model_is_unpriced(self) -> None:
        record = _record(model="mystery-model", ts=PEAK_TS, input=1_000_000)
        snapshot = summarise_records([record], pricing=TEST_PRICING, now=PEAK_TS + 10)
        self.assertEqual(snapshot.total_tokens, 1_000_000)
        self.assertFalse(snapshot.cost_complete)
        self.assertEqual(snapshot.unpriced_calls, 1)
        self.assertEqual(snapshot.total_cost, 0.0)
        self.assertEqual(format_cost(snapshot.total_cost, complete=snapshot.cost_complete), "n/a")


class ParseTests(unittest.TestCase):
    def test_parse_session_attributes_usage_to_model(self) -> None:
        lines = [
            json.dumps(
                {
                    "type": "request/header",
                    "seq": 1,
                    "data": {"header": {"config": {"provider": "deepseek-official", "model": "deepseek-flash"}}},
                }
            ),
            json.dumps({"type": "user/message", "seq": 2, "data": {}}),
            json.dumps(
                {
                    "type": "assistant/message",
                    "seq": 3,
                    "time": PEAK_TS * 1000,
                    "data": {
                        "usage": {
                            "inputTokens": 10,
                            "outputTokens": 5,
                            "cacheReadTokens": 20,
                            "cacheWriteTokens": 2,
                            "totalTokens": 37,
                        },
                        "message": {
                            "source": {
                                "kind": "model",
                                "provider": "deepseek-official",
                                "model": "deepseek-v4-pro",
                            }
                        },
                    },
                }
            ),
            # No source: falls back to the last request/header route.
            json.dumps(
                {
                    "type": "assistant/message",
                    "seq": 4,
                    "time": PEAK_TS * 1000 + 1000,
                    "data": {"usage": {"inputTokens": 1, "outputTokens": 2, "cacheReadTokens": 3}},
                }
            ),
            "not json",
            json.dumps({"type": "session/title", "seq": 5, "data": {"title": "ignored"}}),
        ]
        records = parse_session_lines(lines, "session-test")
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0].model, "deepseek-v4-pro")
        self.assertEqual(records[0].total_tokens, 37)
        self.assertEqual(records[0].timestamp, PEAK_TS)
        self.assertEqual(records[1].model, "deepseek-flash")
        self.assertEqual(records[1].total_tokens, 6)

    def test_aggregates_per_model(self) -> None:
        records = [
            _record(model="a", ts=PEAK_TS, input=100, output=10),
            _record(model="a", ts=PEAK_TS, input=200, output=20),
            _record(model="b", ts=OFFPEAK_TS, input=50, output=5),
        ]
        snapshot = summarise_records(
            records, pricing={**TEST_PRICING, "a": TEST_PRICING["test-model"], "b": TEST_PRICING["test-model"]}, now=OFFPEAK_TS
        )
        self.assertEqual([m.model for m in snapshot.models], ["a", "b"])
        self.assertEqual(snapshot.models[0].calls, 2)
        self.assertEqual(snapshot.models[0].total_tokens, 330)
        self.assertEqual(snapshot.models[1].total_tokens, 55)
        self.assertEqual(snapshot.total_calls, 3)

    def test_usage_rate_window(self) -> None:
        now = OFFPEAK_TS
        recent = _record(ts=now - 10, input=1000)
        old = _record(ts=now - 120, input=5000)
        snapshot = summarise_records([old, recent], pricing=TEST_PRICING, now=now, window_seconds=60)
        self.assertEqual(snapshot.window_tokens, 1000)
        self.assertEqual(snapshot.total_tokens, 6000)
        self.assertAlmostEqual(snapshot.tokens_per_minute, 1000.0)
        self.assertAlmostEqual(snapshot.average_tokens_per_minute, 6000 * 60 / 110)

    def test_short_window_is_not_annualised(self) -> None:
        now = OFFPEAK_TS
        record = _record(ts=now - 5, input=1000)
        snapshot = summarise_records([record], pricing=TEST_PRICING, now=now, window_seconds=60)
        # Only 5 seconds of observed usage: 1000 tokens / 5s = 12,000 tokens/min.
        self.assertAlmostEqual(snapshot.tokens_per_minute, 12000.0)

    def test_formatting(self) -> None:
        self.assertEqual(usage_metrics.format_tokens(1234567), "1,234,567")
        self.assertEqual(format_cost(0.0), "$0.0000")
        self.assertEqual(format_cost(0.0012), "$0.0012")
        self.assertEqual(format_cost(12.3456), "$12.35")
        self.assertEqual(format_cost(2.0, complete=False), "≥ $2.0000")
        self.assertEqual(format_rate(1234.0), "1,234 tok/min")


class SessionFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.session_id = "session-1234"
        self.session_dir = self.home / "sessions" / "--tmp-workspace--" / self.session_id
        self.entries = [
            {
                "type": "assistant/message",
                "seq": 1,
                "time": PEAK_TS * 1000,
                "data": {
                    "usage": {"inputTokens": 100, "outputTokens": 20, "cacheReadTokens": 300},
                    "message": {"source": {"provider": "deepseek-official", "model": "deepseek-flash"}},
                },
            }
        ]

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_tracker_reads_plain_jsonl_and_reports_missing(self) -> None:
        _jsonl(self.session_dir / "session.v4.jsonl", self.entries)
        self.assertEqual(find_session_file(self.session_id, self.home), self.session_dir / "session.v4.jsonl")
        tracker = UsageTracker(self.home)
        snapshot = tracker.refresh([self.session_id, "session-missing"], now=PEAK_TS + 5)
        self.assertEqual(snapshot.total_tokens, 420)
        self.assertEqual(snapshot.total_calls, 1)
        self.assertEqual(snapshot.sessions, [self.session_id])
        self.assertEqual(snapshot.missing_sessions, ["session-missing"])
        self.assertTrue(snapshot.has_data)
        tracker.reset()
        self.assertFalse(tracker.snapshot.has_data)

    def test_tracker_picks_up_appended_usage(self) -> None:
        path = self.session_dir / "session.v4.jsonl"
        _jsonl(path, self.entries)
        tracker = UsageTracker(self.home)
        first = tracker.refresh([self.session_id], now=PEAK_TS + 5)
        self.assertEqual(first.total_tokens, 420)
        self.entries.append(
            {
                "type": "assistant/message",
                "seq": 2,
                "time": (PEAK_TS + 2) * 1000,
                "data": {
                    "usage": {"inputTokens": 50, "outputTokens": 10},
                    "message": {"source": {"provider": "deepseek-official", "model": "deepseek-flash"}},
                },
            }
        )
        _jsonl(path, self.entries)
        second = tracker.refresh([self.session_id], now=PEAK_TS + 10)
        self.assertEqual(second.total_tokens, 420 + 60)
        self.assertEqual(second.total_calls, 2)

    @unittest.skipUnless(shutil.which("zstd"), "zstd binary not available")
    def test_zstd_session_log(self) -> None:
        plain = self.session_dir / "session.v4.jsonl"
        _jsonl(plain, self.entries)
        compressed = self.session_dir / "session.v4.jsonl.zstd"
        subprocess.run(["zstd", "-q", "-f", str(plain), "-o", str(compressed)], check=True)
        plain.unlink()
        self.assertEqual(compressed, find_session_file(self.session_id, self.home))
        self.assertEqual(len(read_session_file(compressed)), 1)
        tracker = UsageTracker(self.home)
        snapshot = tracker.refresh([self.session_id], now=PEAK_TS + 5)
        self.assertEqual(snapshot.total_tokens, 420)

    def test_unsafe_session_id_is_rejected(self) -> None:
        self.assertIsNone(find_session_file("../escape", self.home))
        self.assertIsNone(find_session_file("", self.home))

    def test_dsh_recorded_totals(self) -> None:
        cache = self.home / "storages" / "session_projcache" / "sessions" / f"{self.session_id}.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(
            json.dumps(
                {
                    "record": {
                        "rows": {
                            "tokenUsage": {
                                "val": {
                                    "totals": {
                                        "uncachedInputTokens": 100,
                                        "outputTokens": 20,
                                        "cacheReadTokens": 300,
                                        "cacheWriteTokens": 0,
                                    }
                                }
                            }
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        totals = dsh_recorded_totals(self.session_id, self.home)
        self.assertIsNotNone(totals)
        self.assertEqual(totals["total_tokens"], 420)  # type: ignore[index]
        self.assertEqual(totals["uncached_input_tokens"], 100)  # type: ignore[index]
        self.assertIsNone(dsh_recorded_totals("session-nope", self.home))


if __name__ == "__main__":
    unittest.main()
