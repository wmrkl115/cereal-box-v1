#!/usr/bin/env python3
"""GUI-level test for the token-usage / cost / usage-rate dashboard panels.

Needs a graphical display (this host has DISPLAY=:0).  Run from the project
root::

    python3 -m unittest tests.test_usage_panels_gui -v

The test feeds a temporary DSH home with a synthetic session log and checks the
dashboard labels and per-model table, so it does not depend on real API usage.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import usage_metrics  # noqa: E402

PEAK_TS = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc).timestamp()  # Friday 08:00 UTC
SESSION_ID = "session-panel-test"


@unittest.skipUnless(
    os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"),
    "no graphical display available",
)
class UsagePanelsTest(unittest.TestCase):
    def setUp(self) -> None:
        import cereal_box_gui

        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "pipeline.py").write_text("# placeholder\n", encoding="utf-8")
        self.dsh_home = self.root / "dsh"
        session_file = (
            self.dsh_home / "sessions" / "--tmp-workspace--" / SESSION_ID / "session.v4.jsonl"
        )
        session_file.parent.mkdir(parents=True)
        entries = [
            {
                "type": "assistant/message",
                "seq": 1,
                "time": PEAK_TS * 1000,
                "data": {
                    "usage": {"inputTokens": 1000, "outputTokens": 100, "cacheReadTokens": 0},
                    "message": {
                        "source": {
                            "kind": "model",
                            "provider": "deepseek-official",
                            "model": "deepseek-flash",
                        }
                    },
                },
            },
            {
                "type": "assistant/message",
                "seq": 2,
                "time": PEAK_TS * 1000 + 1000,
                "data": {
                    "usage": {"inputTokens": 2000, "outputTokens": 200, "cacheReadTokens": 0},
                    "message": {
                        "source": {
                            "kind": "model",
                            "provider": "deepseek-official",
                            "model": "deepseek-v4-pro",
                        }
                    },
                },
            },
        ]
        session_file.write_text(
            "\n".join(json.dumps(entry) for entry in entries) + "\n", encoding="utf-8"
        )
        self.expected = usage_metrics.summarise_records(
            usage_metrics.parse_session_lines(session_file.read_text().splitlines(), SESSION_ID),
            pricing=usage_metrics.load_pricing(),
            now=PEAK_TS + 5,
        )
        self.app = cereal_box_gui.CerealBoxStation(self.workspace, self.workspace / "init.py")
        self.app.root.withdraw()
        self.app.usage_tracker = usage_metrics.UsageTracker(self.dsh_home)
        self.app.state.manager["session_id"] = SESSION_ID
        self.app._usage_last_refresh = 0.0
        self.app._refresh_usage_panels()

    def tearDown(self) -> None:
        try:
            self.app.root.destroy()
        except Exception:
            pass
        self.temp.cleanup()

    def test_labels_show_totals_cost_and_rate(self) -> None:
        labels = self.app.usage_metric_labels
        self.assertEqual(labels["tokens"].cget("text"), usage_metrics.format_tokens(3300))
        self.assertEqual(
            labels["cost"].cget("text"),
            usage_metrics.format_cost(self.expected.total_cost, complete=self.expected.cost_complete),
        )
        self.assertTrue(labels["rate"].cget("text").endswith("tok/min"))
        self.assertTrue(labels["cost_rate"].cget("text").endswith("/hr"))
        self.assertIn("2 calls", self.app.usage_note.cget("text"))

    def test_table_lists_each_model_with_usage_and_cost(self) -> None:
        tree = self.app.usage_tree
        rows = [tree.item(item, "values") for item in tree.get_children()]
        self.assertEqual(len(rows), 2)
        by_model = {row[0]: row for row in rows}
        self.assertEqual(by_model["deepseek-flash"][1], "1")
        self.assertEqual(by_model["deepseek-flash"][5], "1,100")
        self.assertEqual(by_model["deepseek-v4-pro"][5], "2,200")
        flash_usage = next(m for m in self.expected.models if m.model == "deepseek-flash")
        self.assertEqual(
            by_model["deepseek-flash"][6],
            usage_metrics.format_cost(flash_usage.cost_usd, complete=True),
        )

    def test_missing_session_is_reported_not_crashing(self) -> None:
        self.app.state.manager["session_id"] = "session-does-not-exist"
        self.app._usage_last_refresh = 0.0
        self.app._refresh_usage_panels()
        self.assertIn("not found", self.app.usage_note.cget("text"))
        self.assertEqual(self.app.usage_metric_labels["tokens"].cget("text"), "0")
        self.assertEqual(len(self.app.usage_tree.get_children()), 0)

    def test_worker_sessions_are_included(self) -> None:
        self.app.state.manager["session_id"] = ""
        worker = self.app.state._worker("worker-1")
        worker["session_id"] = SESSION_ID
        self.app._usage_last_refresh = 0.0
        self.app._refresh_usage_panels()
        self.assertEqual(self.app.usage_metric_labels["tokens"].cget("text"), "3,300")


if __name__ == "__main__":
    unittest.main()
