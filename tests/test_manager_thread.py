#!/usr/bin/env python3
"""Tests for Manager thread identity, window preselection, and worker separation."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import init  # noqa: E402
import manager_thread  # noqa: E402
import pipeline  # noqa: E402
from manager_thread import ManagerThread, ManagerThreadError  # noqa: E402


class FakeDSHClient:
    """A small model of DSH's Session lifecycle for these tests.

    It deliberately reproduces the DSH nuance that ``session/create`` does not
    reopen a started Session: it returns that Session only while blank and
    otherwise creates a new identity.  The Manager code must therefore never
    send a recorded id through ``create_session``.
    """

    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, object]] = {}
        self.create_calls = 0
        self.created_ids: list[str] = []
        self.exists_calls: list[str] = []
        self.permission_calls: list[str] = []

    def set_permission(self, session_id: str, preset: str = pipeline.FULL_ACCESS_PRESET) -> None:
        self.permission_calls.append(session_id)
        existing = self.sessions.get(session_id)
        if existing is None or existing["started"]:
            # Mirrors DSH: permissionPresets/set only accepts a live Session.
            raise pipeline.DSHAPIError("gateway/bad-request", "permission: no live session")
        existing["permission"] = preset

    def create_session(self, cwd: Path, session_id: str | None = None) -> str:
        self.create_calls += 1
        if session_id is not None:
            existing = self.sessions.get(session_id)
            if existing is not None and existing["cwd"] == str(cwd) and not existing["started"]:
                return session_id
        new_id = f"session-fake-{self.create_calls}"
        self.sessions[new_id] = {"cwd": str(cwd), "started": False}
        self.created_ids.append(new_id)
        return new_id

    def session_exists(self, session_id: str) -> bool:
        self.exists_calls.append(session_id)
        return session_id in self.sessions

    def start_turn(self, session_id: str) -> None:
        self.sessions[session_id]["started"] = True


class ManagerThreadIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.manager_dir = Path(self.tmp.name) / "Manager"
        self.manager_dir.mkdir()
        self.addCleanup(self.tmp.cleanup)

    def test_new_run_creates_exactly_one_session_and_persists_it(self) -> None:
        client = FakeDSHClient()
        thread = ManagerThread.new_run(self.manager_dir)

        session_id = thread.attach(client, allow_create=True)

        self.assertEqual(client.create_calls, 1)
        self.assertEqual(session_id, "session-fake-1")
        self.assertTrue(thread.state_path.is_file())
        saved = json.loads(thread.state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["session_id"], session_id)
        self.assertEqual(saved["run_id"], thread.run_id)
        self.assertEqual(saved["cwd"], str(self.manager_dir))
        self.assertFalse([p for p in self.manager_dir.iterdir() if p.name.endswith(".tmp")])

    def test_reattach_reuses_recorded_session_without_calling_create(self) -> None:
        client = FakeDSHClient()
        original = ManagerThread.new_run(self.manager_dir)
        session_id = original.attach(client, allow_create=True)
        client.start_turn(session_id)  # the Manager has already used its thread

        loaded = ManagerThread.load(self.manager_dir)
        creates_before = client.create_calls
        reused = loaded.resume(client)

        self.assertEqual(reused, session_id)
        self.assertEqual(client.create_calls, creates_before)
        self.assertEqual(client.created_ids, [session_id])
        self.assertEqual(loaded.session_id, session_id)
        self.assertEqual(loaded.run_id, original.run_id)

    def test_missing_recorded_session_is_an_error_not_a_new_thread(self) -> None:
        client = FakeDSHClient()
        thread = ManagerThread.new_run(self.manager_dir)
        session_id = thread.attach(client, allow_create=True)
        del client.sessions[session_id]
        creates_before = client.create_calls

        loaded = ManagerThread.load(self.manager_dir)
        with self.assertRaises(ManagerThreadError):
            loaded.resume(client)
        with self.assertRaises(ManagerThreadError):
            loaded.attach(client, allow_create=True)

        self.assertEqual(client.create_calls, creates_before)
        self.assertEqual(loaded.session_id, session_id)
        self.assertEqual(
            json.loads(thread.state_path.read_text(encoding="utf-8"))["session_id"],
            session_id,
        )

    def test_new_run_does_not_adopt_a_previous_run(self) -> None:
        client = FakeDSHClient()
        first = ManagerThread.new_run(self.manager_dir)
        first_id = first.attach(client, allow_create=True)

        second = ManagerThread.new_run(self.manager_dir)
        self.assertEqual(second.session_id, "")
        self.assertNotEqual(second.run_id, first.run_id)
        second_id = second.attach(client, allow_create=True)

        self.assertNotEqual(second_id, first_id)
        self.assertEqual(client.create_calls, 2)
        saved = json.loads(second.state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["session_id"], second_id)
        self.assertEqual(saved["run_id"], second.run_id)

    def test_load_missing_or_corrupt_state_raises(self) -> None:
        with self.assertRaises(ManagerThreadError):
            ManagerThread.load(self.manager_dir)
        (self.manager_dir / manager_thread.THREAD_STATE_FILE).write_text("{bad json", encoding="utf-8")
        with self.assertRaises(ManagerThreadError):
            ManagerThread.load(self.manager_dir)

    def test_load_rejects_state_recorded_for_another_directory(self) -> None:
        client = FakeDSHClient()
        original = ManagerThread.new_run(self.manager_dir)
        original.attach(client, allow_create=True)
        other_dir = Path(self.tmp.name) / "OtherManager"
        other_dir.mkdir()
        state_text = original.state_path.read_text(encoding="utf-8").replace(
            str(self.manager_dir), str(other_dir)
        )
        original.state_path.write_text(state_text, encoding="utf-8")
        with self.assertRaises(ManagerThreadError):
            ManagerThread.load(self.manager_dir)

    def test_bind_requires_a_session_id(self) -> None:
        thread = ManagerThread.new_run(self.manager_dir)
        with self.assertRaises(ManagerThreadError):
            thread.bind("")
        with self.assertRaises(ManagerThreadError):
            thread.save()


class WorkerSessionTests(unittest.TestCase):
    def test_workers_create_separate_sessions_and_never_reuse_by_accident(self) -> None:
        client = FakeDSHClient()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker_one = root / "worker-1"
            worker_two = root / "worker-2"
            worker_one.mkdir()
            worker_two.mkdir()

            first = pipeline.open_worker_session(client, worker_one)
            second = pipeline.open_worker_session(client, worker_two)

        self.assertNotEqual(first, second)
        self.assertEqual(client.create_calls, 2)

    def test_worker_reattach_uses_recorded_session_without_create(self) -> None:
        client = FakeDSHClient()
        with tempfile.TemporaryDirectory() as tmp:
            worker_dir = Path(tmp)
            session_id = pipeline.open_worker_session(client, worker_dir)
            client.start_turn(session_id)
            creates_before = client.create_calls

            reused = pipeline.open_worker_session(client, worker_dir, session_id)

        self.assertEqual(reused, session_id)
        self.assertEqual(client.create_calls, creates_before)

    def test_worker_reattach_refuses_missing_session(self) -> None:
        client = FakeDSHClient()
        creates_before = client.create_calls
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError):
                pipeline.open_worker_session(client, Path(tmp), "session-gone")
        self.assertEqual(client.create_calls, creates_before)


class StartWorkerTests(unittest.TestCase):
    def _run_start_worker(self, state: pipeline.WorkerState, client: FakeDSHClient, **kwargs):
        original_launch = pipeline.launch_terminal
        original_wait = pipeline.wait_for_dsh_url
        original_client = pipeline.DSHClient
        pipeline.launch_terminal = lambda title, command: None
        pipeline.wait_for_dsh_url = lambda path, timeout: "http://127.0.0.1:3999/?token=test"
        pipeline.DSHClient = lambda url: client
        try:
            pipeline.start_worker(state, state.directory, 1.0, **kwargs)
        finally:
            pipeline.launch_terminal = original_launch
            pipeline.wait_for_dsh_url = original_wait
            pipeline.DSHClient = original_client

    def test_new_worker_session_is_created_and_gets_permission(self) -> None:
        client = FakeDSHClient()
        with tempfile.TemporaryDirectory() as tmp:
            state = pipeline.WorkerState(name="worker-1", directory=Path(tmp), port=3999, command="test")
            self._run_start_worker(state, client)
        self.assertEqual(client.create_calls, 1)
        self.assertEqual(client.permission_calls, [state.session_id])
        self.assertEqual(state.session_id, "session-fake-1")

    def test_reattached_cold_session_is_not_created_or_permission_rewritten(self) -> None:
        client = FakeDSHClient()
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            original = pipeline.open_worker_session(client, directory)
            client.start_turn(original)  # persisted, now cold/live but started
            client.permission_calls.clear()
            creates_before = client.create_calls
            state = pipeline.WorkerState(name="Manager", directory=directory, port=3999, command="test")
            self._run_start_worker(state, client, resume_session_id=original)
        self.assertEqual(state.session_id, original)
        self.assertEqual(client.create_calls, creates_before)
        self.assertEqual(client.permission_calls, [])

    def test_reattach_to_missing_session_fails_before_permission_change(self) -> None:
        client = FakeDSHClient()
        with tempfile.TemporaryDirectory() as tmp:
            state = pipeline.WorkerState(name="Manager", directory=Path(tmp), port=3999, command="test")
            with self.assertRaises(RuntimeError):
                self._run_start_worker(state, client, resume_session_id="session-missing")
        self.assertEqual(client.create_calls, 0)
        self.assertEqual(client.permission_calls, [])


class WindowBindingTests(unittest.TestCase):
    def test_session_selection_script_sets_dsh_current_session(self) -> None:
        session_id = "session-window-test-123"
        script = pipeline.session_selection_script(session_id)
        expected_value = json.dumps(json.dumps({"sessionId": session_id}))
        self.assertIn("localStorage.setItem('dsh.sessions.current'", script)
        self.assertIn(expected_value, script)

    def _state(self) -> pipeline.WorkerState:
        return pipeline.WorkerState(
            name="Manager",
            directory=Path("/tmp"),
            port=3999,
            token_url="http://127.0.0.1:3999/?token=test",
            session_id="session-window-test-123",
        )

    def test_require_preselection_does_not_use_unpinned_fallback_without_websocket(self) -> None:
        with mock.patch.object(pipeline, "websocket", None), mock.patch.object(
            pipeline.shutil, "which", side_effect=lambda name: "/usr/bin/google-chrome"
        ):
            with self.assertRaises(RuntimeError):
                pipeline.launch_chrome_tabs(
                    [(self._state(), self._state().token_url)],
                    require_preselection=True,
                )

    def test_require_preselection_does_not_use_unpinned_fallback_without_chrome(self) -> None:
        with mock.patch.object(pipeline.shutil, "which", return_value=None):
            with self.assertRaises(RuntimeError):
                pipeline.launch_chrome_tabs(
                    [(self._state(), self._state().token_url)],
                    require_preselection=True,
                )


class ManagerGuardTests(unittest.TestCase):
    def test_ask_manager_refuses_a_different_thread(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manager_dir = Path(tmp)
            state = pipeline.WorkerState(
                name="Manager",
                directory=manager_dir,
                port=3999,
                command="test",
            )
            thread = ManagerThread.new_run(manager_dir)
            thread.bind("session-recorded")
            state.session_id = "session-other"
            with self.assertRaises(RuntimeError):
                init.ask_manager(state, "prompt", "TRIAGE", 1, thread=thread)

    def test_start_manager_passes_recorded_session_id_for_reattach(self) -> None:
        calls: list[dict[str, object]] = []

        def fake_start_worker(state, results_dir, serve_timeout, **kwargs):
            calls.append({"resume_session_id": kwargs.get("resume_session_id")})
            state.session_id = kwargs.get("resume_session_id") or "session-new"

        original_start_worker = pipeline.start_worker
        original_find_free_port = pipeline.find_free_port
        original_kill = pipeline.kill_port_listeners
        original_close = pipeline.close_terminal
        original_log = pipeline.append_log

        pipeline.start_worker = fake_start_worker
        pipeline.find_free_port = lambda start: 3999
        pipeline.kill_port_listeners = lambda port: None
        pipeline.close_terminal = lambda process: None
        pipeline.append_log = lambda path, text: None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manager_dir = root / "Manager"
                manager_dir.mkdir()
                thread = ManagerThread.new_run(manager_dir)
                thread.bind("session-existing")
                state = init.start_manager(root, "request", 1.0, thread=thread)
                self.assertEqual(state.session_id, "session-existing")
                self.assertEqual(calls[-1]["resume_session_id"], "session-existing")
                self.assertTrue((manager_dir / "manager-thread.json").is_file())

                fresh_root = root / "fresh-root"
                fresh_dir = fresh_root / "Manager"
                fresh_dir.mkdir(parents=True)
                fresh_thread = ManagerThread.new_run(fresh_dir)
                fresh_state = init.start_manager(fresh_root, "request", 1.0, thread=fresh_thread)
                self.assertEqual(fresh_state.session_id, "session-new")
                self.assertIsNone(calls[-1]["resume_session_id"])
                self.assertEqual(fresh_thread.session_id, "session-new")
                self.assertTrue((fresh_dir / "manager-thread.json").is_file())
        finally:
            pipeline.start_worker = original_start_worker
            pipeline.find_free_port = original_find_free_port
            pipeline.kill_port_listeners = original_kill
            pipeline.close_terminal = original_close
            pipeline.append_log = original_log


if __name__ == "__main__":
    unittest.main()
