#!/usr/bin/env python3
"""Tests for the station event protocol, state model, API-key store and live reports."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import apikey_store  # noqa: E402
import cereal_box_gui  # noqa: E402
import cereal_events  # noqa: E402
import init  # noqa: E402
import pipeline  # noqa: E402
from station_state import StationState  # noqa: E402


def plan_json(count: int, reason: str | None = None) -> str:
    data: dict[str, object] = {
        "work_name": "station-test",
        "summary": "test the station",
        "jobs": [{"worker": f"worker-{i}", "command": f"do part {i}"} for i in range(1, count + 1)],
    }
    if reason is not None:
        data["agent_count_reason"] = reason
    return json.dumps(data)


class EventProtocolTests(unittest.TestCase):
    def test_event_line_round_trip(self) -> None:
        line = cereal_events.format_event_payload("plan", work_name="x", jobs=[{"worker": "worker-1"}])
        parsed = cereal_events.parse_event_line(line)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["event"], "plan")
        self.assertEqual(parsed["work_name"], "x")
        self.assertIsNone(cereal_events.parse_event_line("plain human log line"))

    def test_emit_event_is_silent_without_event_mode(self) -> None:
        output = io.StringIO()
        cereal_events.set_event_mode(False)
        with redirect_stdout(output):
            cereal_events.emit_event("test_event", value=1)
        self.assertEqual(output.getvalue(), "")

    def test_emit_event_writes_prefixed_json_when_enabled(self) -> None:
        output = io.StringIO()
        cereal_events.set_event_mode(True)
        try:
            with redirect_stdout(output):
                cereal_events.emit_event("test_event", source="pipeline", value=1)
        finally:
            cereal_events.set_event_mode(False)
        line = output.getvalue().strip()
        parsed = cereal_events.parse_event_line(line)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["event"], "test_event")
        self.assertEqual(parsed["source"], "pipeline")
        self.assertEqual(parsed["value"], 1)


class StationStateTests(unittest.TestCase):
    def test_full_run_flow(self) -> None:
        state = StationState(Path("/tmp/cereal-box-test"))
        state.begin("make a website")
        events = [
            {"event": "run_started", "ts": 1},
            {"event": "manager_ready", "ts": 2, "port": 3081, "session_id": "session-12345678", "log_path": "/tmp/log"},
            {"event": "manager_prompt", "ts": 3, "label": "TRIAGE-1"},
            {"event": "plan", "ts": 4, "work_name": "site", "summary": "build site", "agent_count": 2, "reason": "", "jobs": [{"worker": "worker-1", "command": "html"}, {"worker": "worker-2", "command": "css"}]},
            {"event": "manager_prompt", "ts": 5, "label": "PROGRESS-1"},
            {"event": "manager_answer", "ts": 6, "label": "PROGRESS-1", "text": "worker-1 is writing HTML."},
            {"event": "pipeline_launching", "ts": 7, "work_name": "site", "results_dir": "/tmp/results/site"},
            {"event": "worker_starting", "ts": 8, "worker": "worker-1", "port": 3082, "command": "html", "directory": "/tmp/worker-1"},
            {"event": "worker_ready", "ts": 9, "worker": "worker-1", "session_id": "sess-a", "port": 3082},
            {"event": "worker_action", "ts": 10, "worker": "worker-1", "action": "Write(index.html)"},
            {"event": "worker_status", "ts": 11, "worker": "worker-1", "status": "completed", "error": ""},
            {"event": "worker_collected", "ts": 12, "worker": "worker-1", "files": ["index.html"]},
            {"event": "worker_status", "ts": 13, "worker": "worker-2", "status": "failed", "error": "boom"},
            {"event": "pipeline_finished", "ts": 14, "exit_code": 1, "work_name": "site", "results_dir": "/tmp/results/site", "states": [
                {"worker": "worker-1", "status": "completed", "error": "", "session_id": "sess-a", "port": 3082, "collected": ["index.html"], "command": "html"},
                {"worker": "worker-2", "status": "failed", "error": "boom", "session_id": "sess-b", "port": 3083, "collected": [], "command": "css"},
            ]},
            {"event": "pipeline_exit", "ts": 15, "exit_code": 1},
            {"event": "briefing", "ts": 16, "text": "Briefing text", "work_name": "site", "results_dir": "/tmp/results/site", "result_files": ["index.html (12 bytes)"], "exit_code": 1},
            {"event": "done", "ts": 17, "exit_code": 1},
        ]
        for event in events:
            state.apply_event(event)
        self.assertEqual(state.phase, "done_with_errors")
        self.assertFalse(state.running)
        self.assertEqual(state.work_name, "site")
        self.assertEqual(state.results_dir, "/tmp/results/site")
        self.assertEqual(state.briefing_text, "Briefing text")
        counts = state.counts()
        self.assertEqual(counts["total"], 2)
        self.assertEqual(counts["completed"], 1)
        self.assertEqual(counts["failed"], 1)
        self.assertEqual([w["name"] for w in state.sorted_workers()], ["worker-1", "worker-2"])
        self.assertEqual(state.workers["worker-1"]["actions"], ["Write(index.html)"])
        self.assertEqual(state.workers["worker-1"]["collected"], ["index.html"])
        self.assertTrue(any(r["kind"] == "progress" for r in state.reports))
        self.assertTrue(any(r["kind"] == "plan" for r in state.reports))
        self.assertEqual(state.manager["session_id"], "session-12345678")

    def test_confirm_and_abort_flow(self) -> None:
        state = StationState(Path("/tmp/x"))
        state.begin("many things")
        state.apply_event({"event": "plan", "work_name": "w", "summary": "s", "agent_count": 6, "reason": "big", "jobs": []})
        state.apply_event({"event": "confirm_agents", "count": 6, "reason": "big", "message": "warn"})
        self.assertIsNotNone(state.confirm_request)
        state.apply_event({"event": "agents_aborted", "count": 6})
        state.apply_event({"event": "done", "exit_code": 1, "aborted": True})
        self.assertTrue(state.aborted)
        self.assertEqual(state.phase, "aborted")
        self.assertIsNone(state.confirm_request)

    def test_elapsed_time(self) -> None:
        state = StationState(Path("/tmp/x"))
        state.begin("x")
        state.started_at = 100.0
        state.finished_at = 165.0
        self.assertEqual(cereal_box_gui.CerealBoxStation._format_elapsed(state.elapsed), "01:05")


class PipelineEventTests(unittest.TestCase):
    def test_start_worker_emits_starting_and_ready_events(self) -> None:
        class FakeClient:
            def __init__(self, url: str) -> None:
                self.url = url

            def create_session(self, directory: Path) -> str:
                return "session-abc"

            def set_permission(self, session_id: str) -> None:
                pass

        original = (pipeline.launch_terminal, pipeline.wait_for_dsh_url, pipeline.DSHClient)
        output = io.StringIO()
        cereal_events.set_event_mode(True)
        try:
            pipeline.launch_terminal = lambda title, command: None  # type: ignore[assignment]

            def fake_wait(path: Path, timeout: float) -> str:
                path.write_text("dsh web: http://127.0.0.1:3999/?token=test\n", encoding="utf-8")
                return "http://127.0.0.1:3999/?token=test"

            pipeline.wait_for_dsh_url = fake_wait  # type: ignore[assignment]
            pipeline.DSHClient = FakeClient  # type: ignore[assignment]
            with tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                worker = root / "worker-1"
                results = root / "work-results" / "w"
                results.mkdir(parents=True)
                state = pipeline.WorkerState(name="worker-1", directory=worker, port=3999, command="do it", clean_worker_dir=True)
                with redirect_stdout(output):
                    pipeline.start_worker(state, results, serve_timeout=1)
        finally:
            cereal_events.set_event_mode(False)
            pipeline.launch_terminal, pipeline.wait_for_dsh_url, pipeline.DSHClient = original
        events = [cereal_events.parse_event_line(line) for line in output.getvalue().splitlines()]
        events = [event for event in events if event]
        self.assertEqual([event["event"] for event in events], ["worker_starting", "worker_ready"])
        self.assertEqual(events[0]["worker"], "worker-1")
        self.assertEqual(events[1]["session_id"], "session-abc")

    def test_manager_session_does_not_emit_worker_events(self) -> None:
        class FakeClient:
            def __init__(self, url: str) -> None:
                self.url = url

            def create_session(self, directory: Path) -> str:
                return "session-manager"

            def set_permission(self, session_id: str) -> None:
                pass

        original = (pipeline.launch_terminal, pipeline.wait_for_dsh_url, pipeline.DSHClient)
        output = io.StringIO()
        cereal_events.set_event_mode(True)
        try:
            pipeline.launch_terminal = lambda title, command: None  # type: ignore[assignment]

            def fake_wait(path: Path, timeout: float) -> str:
                path.write_text("dsh web: http://127.0.0.1:3998/?token=test\n", encoding="utf-8")
                return "http://127.0.0.1:3998/?token=test"

            pipeline.wait_for_dsh_url = fake_wait  # type: ignore[assignment]
            pipeline.DSHClient = FakeClient  # type: ignore[assignment]
            with tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                manager_dir = root / "Manager"
                state = pipeline.WorkerState(name="Manager", directory=manager_dir, port=3998, command="request")
                with redirect_stdout(output):
                    pipeline.start_worker(state, manager_dir, serve_timeout=1)
        finally:
            cereal_events.set_event_mode(False)
            pipeline.launch_terminal, pipeline.wait_for_dsh_url, pipeline.DSHClient = original
        self.assertNotIn("@@CEREALBOX_EVENT@@", output.getvalue())

    def test_station_state_ignores_manager_worker_events(self) -> None:
        state = StationState(Path("/tmp/x"))
        state.begin("x")
        state.apply_event({"event": "worker_ready", "worker": "Manager", "session_id": "s"})
        state.apply_event({"event": "worker_action", "worker": "Manager", "action": "x"})
        self.assertEqual(state.workers, {})

    def test_run_pipeline_relays_events_and_human_lines(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            script = root / "pipeline.py"
            script.write_text(
                "import json, sys\n"
                "sys.stdin.read()\n"
                "prefix = '@@CEREALBOX_EVENT@@ '\n"
                "print(prefix + json.dumps({'event': 'pipeline_started', 'source': 'pipeline', 'work_name': 'w'}), flush=True)\n"
                "print('human line', flush=True)\n"
                "print(prefix + json.dumps({'event': 'pipeline_finished', 'source': 'pipeline', 'exit_code': 0}), flush=True)\n",
                encoding="utf-8",
            )
            seen = []
            output = io.StringIO()
            with redirect_stdout(output):
                code, text = init.run_pipeline(
                    root,
                    "w",
                    ["do it"],
                    1,
                    1,
                    False,
                    events=True,
                    on_event=seen.append,
                )
        self.assertEqual(code, 0)
        self.assertEqual([event["event"] for event in seen], ["pipeline_started", "pipeline_finished"])
        self.assertIn("human line", text)
        self.assertIn("@@CEREALBOX_EVENT@@", output.getvalue())


class ProgressSnapshotTests(unittest.TestCase):
    def test_snapshot_tracks_workers_and_milestones(self) -> None:
        snapshot = init.ProgressSnapshot(work_name="w", plan_summary="plan", results_dir="/tmp/r")
        self.assertFalse(snapshot.has_workers())
        snapshot.apply_event({"event": "worker_starting", "worker": "worker-1", "command": "c", "port": 1, "directory": "/tmp/w1"})
        self.assertTrue(snapshot.has_workers())
        snapshot.apply_event({"event": "worker_ready", "worker": "worker-1", "session_id": "s", "port": 1})
        snapshot.apply_event({"event": "worker_action", "worker": "worker-1", "action": "Write(a)"})
        snap = snapshot.snapshot()
        self.assertEqual(snap["workers"]["worker-1"]["status"], "running")
        self.assertEqual(snap["workers"]["worker-1"]["action_count"], 1)
        self.assertEqual(snap["workers"]["worker-1"]["last_action"], "Write(a)")
        self.assertFalse(snapshot.apply_event({"event": "worker_status", "worker": "worker-1", "status": "running", "error": ""}))
        self.assertTrue(snapshot.apply_event({"event": "worker_status", "worker": "worker-1", "status": "completed", "error": ""}))

    def test_progress_prompt_mentions_snapshot(self) -> None:
        snapshot = init.ProgressSnapshot(work_name="w", plan_summary="plan")
        snapshot.apply_event({"event": "worker_starting", "worker": "worker-1", "command": "c", "port": 1, "directory": "/tmp/w1"})
        snapshot.apply_event({"event": "worker_action", "worker": "worker-1", "action": "Write(a)"})
        prompt = init.progress_prompt(snapshot.snapshot())
        self.assertIn("worker-1", prompt)
        self.assertIn("Write(a)", prompt)
        self.assertIn("At most 2 short sentences", prompt)


class ProgressReporterTests(unittest.TestCase):
    def test_reporter_skips_unchanged_snapshots_and_reports_progress(self) -> None:
        snapshot = init.ProgressSnapshot(work_name="w", plan_summary="plan")
        snapshot.apply_event({"event": "worker_starting", "worker": "worker-1", "command": "c", "port": 1, "directory": "/tmp/w1"})
        snapshot.apply_event({"event": "worker_action", "worker": "worker-1", "action": "Write(a)"})
        calls = []

        def fake_ask(state, prompt, label, timeout, *, thread=None):
            calls.append((label, prompt))
            return "still working"

        reporter = init.ManagerProgressReporter(
            manager_state=mock.Mock(port=1, log_path=Path("/tmp/log"), terminal_process=None, log=mock.Mock()),
            thread=mock.Mock(session_id="s"),
            interval=5,
            snapshot=snapshot,
            timeout=10,
        )
        output = io.StringIO()
        with mock.patch.object(init, "ask_manager", side_effect=fake_ask), redirect_stdout(output):
            reporter._report(initial=True)
            reporter._report(initial=False)  # unchanged: no new prompt
            snapshot.apply_event({"event": "worker_action", "worker": "worker-1", "action": "Bash(ls)"})
            reporter._report(initial=False)
        self.assertEqual([label for label, _ in calls], ["PROGRESS-1", "PROGRESS-2"])
        self.assertIn("Write(a)", calls[0][1])
        self.assertIn("Bash(ls)", calls[1][1])


class InitEventModeTests(unittest.TestCase):
    def _fake_manager(self, root: Path):
        manager = mock.Mock()
        manager.port = 65500
        manager.session_id = "session-manager-1234"
        manager.terminal_process = None
        manager.log_path = root / "managerlog.txt"
        manager.log = mock.Mock()
        return manager

    def test_event_mode_emits_plan_run_and_done(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "pipeline.py").write_text("# placeholder\n", encoding="utf-8")
            manager = self._fake_manager(root)
            answers = iter([plan_json(2), "final briefing text"])
            output = io.StringIO()
            with (
                mock.patch.object(init, "ask_request", return_value="build two things"),
                mock.patch.object(init, "start_manager", return_value=manager),
                mock.patch.object(init, "ask_manager", side_effect=lambda *a, **k: next(answers)),
                mock.patch.object(init, "run_pipeline", return_value=(0, "pipeline done\n")),
                mock.patch.object(pipeline, "kill_port_listeners"),
                mock.patch.object(pipeline, "close_terminal"),
                redirect_stdout(output),
            ):
                code = init.main(["--root", temp, "--events"])
        self.assertEqual(code, 0)
        events = [cereal_events.parse_event_line(line) for line in output.getvalue().splitlines()]
        events = [event for event in events if event]
        kinds = [event["event"] for event in events]
        for expected in ["run_started", "manager_ready", "plan", "pipeline_launching", "pipeline_exit", "briefing", "done"]:
            self.assertIn(expected, kinds)
        plan_event = next(event for event in events if event["event"] == "plan")
        self.assertEqual(plan_event["agent_count"], 2)
        self.assertEqual(len(plan_event["jobs"]), 2)
        done_event = next(event for event in events if event["event"] == "done")
        self.assertEqual(done_event["exit_code"], 0)

    def test_event_mode_asks_gui_for_agent_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "pipeline.py").write_text("# placeholder\n", encoding="utf-8")
            manager = self._fake_manager(root)
            answers = iter([plan_json(6, "six separate modules"), "final briefing"])
            output = io.StringIO()
            with (
                mock.patch.object(init, "ask_request", return_value="build six things"),
                mock.patch.object(init, "start_manager", return_value=manager),
                mock.patch.object(init, "ask_manager", side_effect=lambda *a, **k: next(answers)),
                mock.patch.object(init, "run_pipeline", return_value=(0, "pipeline done\n")),
                mock.patch.object(pipeline, "kill_port_listeners"),
                mock.patch.object(pipeline, "close_terminal"),
                mock.patch.object(sys, "stdin", io.StringIO("yes\n")),
                redirect_stdout(output),
            ):
                code = init.main(["--root", temp, "--events"])
        self.assertEqual(code, 0)
        events = [cereal_events.parse_event_line(line) for line in output.getvalue().splitlines()]
        events = [event for event in events if event]
        kinds = [event["event"] for event in events]
        self.assertIn("confirm_agents", kinds)
        self.assertIn("agents_confirmed", kinds)
        self.assertLess(kinds.index("confirm_agents"), kinds.index("pipeline_launching"))

    def test_event_mode_aborts_when_gui_says_no(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "pipeline.py").write_text("# placeholder\n", encoding="utf-8")
            manager = self._fake_manager(root)
            output = io.StringIO()
            with (
                mock.patch.object(init, "ask_request", return_value="build six things"),
                mock.patch.object(init, "start_manager", return_value=manager),
                mock.patch.object(init, "ask_manager", return_value=plan_json(6, "six separate modules")),
                mock.patch.object(init, "run_pipeline") as run_pipeline,
                mock.patch.object(pipeline, "kill_port_listeners"),
                mock.patch.object(pipeline, "close_terminal"),
                mock.patch.object(sys, "stdin", io.StringIO("no\n")),
                redirect_stdout(output),
            ):
                code = init.main(["--root", temp, "--events"])
        self.assertEqual(code, 1)
        run_pipeline.assert_not_called()
        events = [cereal_events.parse_event_line(line) for line in output.getvalue().splitlines()]
        events = [event for event in events if event]
        kinds = [event["event"] for event in events]
        self.assertIn("confirm_agents", kinds)
        self.assertIn("agents_aborted", kinds)
        self.assertIn("done", kinds)


class ApiKeyStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.path = self.root / ".credentials.yaml"
        self.path.write_text(
            "version: 1\n\n"
            "# keep this comment\n"
            "refs:\n"
            "  OPENAI_API_KEY: sk-openai-existing\n"
            "  DEEPSEEK_API_KEY: sk-old-key-123456\n"
            "records:\n"
            "  some/record:\n"
            "    kind: api-key\n",
            encoding="utf-8",
        )
        self.path.chmod(0o600)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_status_and_mask(self) -> None:
        status = apikey_store.key_status(self.path)
        self.assertTrue(status["configured"])
        self.assertEqual(status["source"], "stored")
        self.assertIn("3456", status["masked"])
        self.assertTrue(status["masked"].startswith("sk-"))
        self.assertNotIn("sk-old-key-123456", status["masked"])

    def test_save_preserves_other_content_and_permissions(self) -> None:
        apikey_store.save_api_key("sk-new-key-abcdefgh", self.path)
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("# keep this comment", text)
        self.assertIn("OPENAI_API_KEY: sk-openai-existing", text)
        self.assertIn("records:", text)
        self.assertIn("some/record", text)
        self.assertEqual(apikey_store.read_stored_key(self.path), "sk-new-key-abcdefgh")
        self.assertEqual(text.count("DEEPSEEK_API_KEY:"), 1)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_save_creates_versioned_file_when_missing(self) -> None:
        target = self.root / "nested" / ".credentials.yaml"
        apikey_store.save_api_key("sk-fresh-key-123456", target)
        text = target.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("version: 1"))
        self.assertEqual(apikey_store.read_stored_key(target), "sk-fresh-key-123456")

    def test_save_rejects_bad_values(self) -> None:
        for value in ("", "bad key", "sk-a\nsk-b"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    apikey_store.save_api_key(value, self.path)

    def test_remove_key(self) -> None:
        self.assertTrue(apikey_store.remove_api_key(self.path))
        self.assertIsNone(apikey_store.read_stored_key(self.path))
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("OPENAI_API_KEY: sk-openai-existing", text)
        self.assertNotIn("DEEPSEEK_API_KEY", text)
        self.assertFalse(apikey_store.remove_api_key(self.path))

    def test_environment_and_dotenv_precedence(self) -> None:
        empty = self.root / "no-store" / ".credentials.yaml"
        empty.parent.mkdir()
        project = self.root / "project"
        project.mkdir()
        (project / ".env").write_text("DEEPSEEK_API_KEY=sk-project-dotenv\n", encoding="utf-8")
        with mock.patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""}):
            status = apikey_store.key_status(empty, project_dir=project)
        self.assertTrue(status["configured"])
        self.assertEqual(status["source"], "project .env")
        with mock.patch.dict("os.environ", {"DEEPSEEK_API_KEY": "sk-env-key-123456"}):
            status = apikey_store.key_status(empty, project_dir=project)
        self.assertEqual(status["source"], "environment")

    def test_test_api_key_reports_success_and_rejection(self) -> None:
        class Response:
            def __init__(self, status_code: int, payload: dict | None = None) -> None:
                self.status_code = status_code
                self._payload = payload or {}

            def json(self) -> dict:
                return self._payload

        ok = Response(200, {"data": [{"id": "deepseek-chat"}, {"id": "deepseek-reasoner"}]})
        with mock.patch.object(apikey_store.requests, "get", return_value=ok) as get:
            result = apikey_store.test_api_key("sk-test-key-123456")
        self.assertTrue(result["ok"])
        self.assertEqual(result["models"], ["deepseek-chat", "deepseek-reasoner"])
        self.assertEqual(get.call_args.kwargs["headers"]["x-api-key"], "sk-test-key-123456")
        rejected = Response(401)
        with mock.patch.object(apikey_store.requests, "get", return_value=rejected):
            result = apikey_store.test_api_key("sk-test-key-123456")
        self.assertFalse(result["ok"])
        self.assertEqual(result["status_code"], 401)


if __name__ == "__main__":
    unittest.main()
