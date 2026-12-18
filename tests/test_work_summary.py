#!/usr/bin/env python3
"""Tests for the all-works summary feature (backend prompt, digest, save)."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cereal_events  # noqa: E402
import init  # noqa: E402
import pipeline  # noqa: E402
from manager_thread import ManagerThread  # noqa: E402


def make_work(root: Path, name: str, *, summary: bool = True) -> Path:
    results = root / "work-results" / name
    results.mkdir(parents=True)
    if summary:
        (results / "summary.json").write_text(
            json.dumps(
                {
                    "work_name": name,
                    "finished_at": "2026-12-18 10:00:00",
                    "agents": [
                        {"command": "write the report", "status": "completed"},
                        {"command": "check the numbers", "status": "failed"},
                    ],
                }
            ),
            encoding="utf-8",
        )
    (results / "REPORT.md").write_text(
        f"# {name}\nThe deliverable was completed for {name}.\n", encoding="utf-8"
    )
    (results / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (results / ".hidden-lock").write_text("ignore me", encoding="utf-8")
    return results


class CollectWorksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_collects_every_work_and_skips_noise(self) -> None:
        make_work(self.root, "alpha")
        make_work(self.root, "beta", summary=False)
        works = init.collect_works(self.root)
        self.assertEqual([w["name"] for w in works], ["alpha", "beta"])
        alpha = works[0]
        self.assertEqual(alpha["statuses"], {"completed": 1, "failed": 1})
        self.assertIn("write the report", alpha["jobs"][0])
        self.assertEqual(alpha["files"], ["chart.png", "REPORT.md"])
        self.assertEqual([e["file"] for e in alpha["excerpts"]], ["REPORT.md"])
        self.assertIn("deliverable was completed", alpha["excerpts"][0]["text"])
        self.assertEqual(works[1]["statuses"], {})

    def test_prompt_names_all_works_and_forbids_invention(self) -> None:
        make_work(self.root, "alpha")
        works = init.collect_works(self.root)
        prompt = init.summarize_prompt(self.root, works)
        self.assertIn("alpha", prompt)
        self.assertIn("write the report", prompt)
        self.assertIn("The deliverable was completed", prompt)
        self.assertIn("do not invent", prompt.lower())
        self.assertIn("plain", prompt.lower())

    def test_write_summary_saves_under_work_results(self) -> None:
        path = init.write_work_summary(self.root, "  A short human summary.  ")
        self.assertEqual(path, self.root / "work-results" / "work-summary.md")
        self.assertEqual(path.read_text(encoding="utf-8"), "A short human summary.\n")


class SummarizeWorksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "pipeline.py").write_text("# placeholder\n", encoding="utf-8")
        self.manager_dir = self.root / "Manager"
        self.manager_dir.mkdir()
        self.thread = ManagerThread.new_run(self.manager_dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_no_works_reports_without_starting_manager(self) -> None:
        output = io.StringIO()
        cereal_events.set_event_mode(True)
        try:
            with mock.patch.object(init, "start_manager") as start:
                with redirect_stdout(output):
                    code = init.summarize_works(
                        self.root, self.thread, manager_timeout=1, serve_timeout=1
                    )
        finally:
            cereal_events.set_event_mode(False)
        self.assertEqual(code, 0)
        self.assertFalse(start.called)
        events = [
            cereal_events.parse_event_line(line)
            for line in output.getvalue().splitlines()
            if cereal_events.parse_event_line(line)
        ]
        summary_events = [event for event in events if event["event"] == "works_summary"]
        self.assertEqual(len(summary_events), 1)
        self.assertIn("no completed works", summary_events[0]["text"].lower())

    def test_manager_summary_is_saved_and_emitted(self) -> None:
        make_work(self.root, "alpha")
        manager = SimpleNamespace(
            port=3999,
            session_id="session-test",
            log_path=self.manager_dir / "managerlog.txt",
            terminal_process=None,
            log=lambda message: None,
        )
        summary = "Alpha is done: the report and chart are ready."
        output = io.StringIO()
        cereal_events.set_event_mode(True)
        try:
            with mock.patch.object(init, "start_manager", return_value=manager), mock.patch.object(
                init, "ask_manager", return_value=summary
            ) as ask, mock.patch.object(pipeline, "kill_port_listeners"), mock.patch.object(
                pipeline, "close_terminal"
            ):
                with redirect_stdout(output):
                    code = init.summarize_works(
                        self.root, self.thread, manager_timeout=5, serve_timeout=5
                    )
        finally:
            cereal_events.set_event_mode(False)
        self.assertEqual(code, 0)
        ask.assert_called_once()
        prompt = ask.call_args.args[1]
        label = ask.call_args.args[2]
        self.assertEqual(label, "WORK SUMMARY")
        self.assertIn("alpha", prompt)
        saved = self.root / "work-results" / "work-summary.md"
        self.assertEqual(saved.read_text(encoding="utf-8"), summary + "\n")
        events = [
            cereal_events.parse_event_line(line)
            for line in output.getvalue().splitlines()
            if cereal_events.parse_event_line(line)
        ]
        summary_events = [event for event in events if event["event"] == "works_summary"]
        self.assertEqual(len(summary_events), 1)
        self.assertEqual(summary_events[0]["text"], summary)
        self.assertEqual(summary_events[0]["summary_path"], str(saved))
        self.assertEqual(summary_events[0]["works"], ["alpha"])


if __name__ == "__main__":
    unittest.main()
