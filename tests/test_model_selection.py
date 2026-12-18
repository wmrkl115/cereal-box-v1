#!/usr/bin/env python3
"""Tests for the DeepSeek model selector and the not-affiliated disclaimers."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import deepseek_models  # noqa: E402
import init  # noqa: E402
import pipeline  # noqa: E402
from manager_thread import ManagerThread  # noqa: E402

V4_PRO = "deepseek-v4-pro"
FLASH = "deepseek-flash"


class ModelCatalogTests(unittest.TestCase):
    def test_provider_and_offered_models(self) -> None:
        self.assertEqual(deepseek_models.PROVIDER, "deepseek-official")
        self.assertEqual(deepseek_models.MODEL_IDS, (FLASH, V4_PRO))
        self.assertIsNotNone(deepseek_models.find(FLASH))
        self.assertIsNotNone(deepseek_models.find(V4_PRO))
        self.assertIsNone(deepseek_models.find("not-a-model"))

    def test_selector_labels_round_trip_to_model_ids(self) -> None:
        labels = deepseek_models.selector_labels()
        self.assertIn(deepseek_models.DEFAULT_LABEL, labels)
        for choice in deepseek_models.MODEL_CHOICES:
            label = deepseek_models.display_for(choice.id)
            self.assertIn(label, labels)
            self.assertEqual(deepseek_models.id_for_display(label), choice.id)
        self.assertEqual(deepseek_models.id_for_display(deepseek_models.DEFAULT_LABEL), "")
        self.assertEqual(deepseek_models.id_for_display("unknown"), "")
        self.assertEqual(deepseek_models.label_for(V4_PRO), "DeepSeek-V4-Pro")
        self.assertEqual(deepseek_models.label_for("unknown"), "DSH default")


class SelectModelRpcTests(unittest.TestCase):
    def _client(self, rpc_result):
        client = pipeline.DSHClient.__new__(pipeline.DSHClient)
        client.rpc = mock.Mock(return_value=rpc_result)  # type: ignore[attr-defined]
        return client

    def test_select_model_sends_provider_and_model_to_dsh(self) -> None:
        client = self._client(
            {"selected": {"provider": deepseek_models.PROVIDER, "model": V4_PRO}}
        )
        selected = client.select_model("session-1", V4_PRO)
        self.assertEqual(selected["model"], V4_PRO)
        client.rpc.assert_called_once_with(  # type: ignore[attr-defined]
            "session",
            "selectModel",
            {
                "request": {
                    "sessionId": "session-1",
                    "provider": "deepseek-official",
                    "model": V4_PRO,
                }
            },
        )

    def test_select_model_rejects_an_unconfirmed_selection(self) -> None:
        client = self._client(
            {"selected": {"provider": deepseek_models.PROVIDER, "model": FLASH}}
        )
        with self.assertRaises(pipeline.DSHAPIError):
            client.select_model("session-1", V4_PRO)

    def test_select_model_needs_a_model_id(self) -> None:
        client = self._client({"selected": {"provider": "deepseek-official", "model": FLASH}})
        with self.assertRaises(ValueError):
            client.select_model("session-1", "")


class FakeModelClient:
    """Minimal stand-in for DSHClient used by start_worker tests."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.model_calls: list[tuple[str, str, str]] = []
        self.permission_calls: list[tuple[str, str]] = []

    def create_session(self, cwd: Path, session_id: str | None = None) -> str:
        return "session-model"

    def session_exists(self, session_id: str) -> bool:
        return True

    def set_permission(self, session_id: str, preset: str = pipeline.FULL_ACCESS_PRESET) -> None:
        self.permission_calls.append((session_id, preset))

    def select_model(
        self,
        session_id: str,
        model: str,
        provider: str = deepseek_models.PROVIDER,
    ) -> dict[str, str]:
        self.model_calls.append((session_id, provider, model))
        if self.fail:
            raise pipeline.DSHAPIError(
                "session/model-unavailable",
                f"{provider}/{model} is not available",
            )
        return {"provider": provider, "model": model}


class StartWorkerModelTests(unittest.TestCase):
    def _run_start_worker(self, client: FakeModelClient, model: str):
        original_launch = pipeline.launch_terminal
        original_wait = pipeline.wait_for_dsh_url
        original_client = pipeline.DSHClient
        pipeline.launch_terminal = lambda title, command: None  # type: ignore[assignment]
        pipeline.wait_for_dsh_url = (  # type: ignore[assignment]
            lambda path, timeout: "http://127.0.0.1:3999/?token=test"
        )
        pipeline.DSHClient = lambda url: client  # type: ignore[assignment]
        try:
            with tempfile.TemporaryDirectory() as temp:
                state = pipeline.WorkerState(
                    name="worker-1",
                    directory=Path(temp),
                    port=3999,
                    command="test",
                )
                pipeline.start_worker(state, state.directory, 1.0, model=model)
                return state, state.log_path.read_text(encoding="utf-8")
        finally:
            pipeline.launch_terminal = original_launch
            pipeline.wait_for_dsh_url = original_wait
            pipeline.DSHClient = original_client

    def test_start_worker_selects_the_requested_model(self) -> None:
        client = FakeModelClient()
        state, log = self._run_start_worker(client, V4_PRO)
        self.assertEqual(state.model, V4_PRO)
        self.assertEqual(client.model_calls, [("session-model", "deepseek-official", V4_PRO)])
        self.assertIn("MODEL: deepseek-official/deepseek-v4-pro", log)
        self.assertIn("DeepSeek-V4-Pro", log)

    def test_start_worker_leaves_the_default_alone_without_a_model(self) -> None:
        client = FakeModelClient()
        state, log = self._run_start_worker(client, "")
        self.assertEqual(state.model, "")
        self.assertEqual(client.model_calls, [])
        self.assertNotIn("MODEL:", log)

    def test_start_worker_reports_an_unavailable_model(self) -> None:
        client = FakeModelClient(fail=True)
        with self.assertRaises(RuntimeError) as caught:
            self._run_start_worker(client, V4_PRO)
        self.assertIn("could not select DeepSeek model", str(caught.exception))
        self.assertIn("session/model-unavailable", str(caught.exception))


class InitForwardingTests(unittest.TestCase):
    def _run_pipeline_with_script(self, script_text: str, model: str):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "pipeline.py").write_text(script_text, encoding="utf-8")
            code, output = init.run_pipeline(
                root,
                "work",
                ["do it"],
                1,
                1,
                True,
                model=model,
            )
            return code, output

    def test_run_pipeline_forwards_model_to_a_supporting_pipeline(self) -> None:
        script = (
            "import sys\n"
            "sys.stdin.read()\n"
            "# argparse supports --model\n"
            "print('ARGV=' + '|'.join(sys.argv[1:]), flush=True)\n"
        )
        code, output = self._run_pipeline_with_script(script, V4_PRO)
        self.assertEqual(code, 0)
        self.assertIn("--model|deepseek-v4-pro", output)
        self.assertNotIn("does not accept --model", output)

    def test_run_pipeline_warns_and_skips_model_for_an_older_pipeline(self) -> None:
        script = (
            "import sys\n"
            "sys.stdin.read()\n"
            "print('ARGV=' + '|'.join(sys.argv[1:]), flush=True)\n"
        )
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            code, output = self._run_pipeline_with_script(script, V4_PRO)
        self.assertEqual(code, 0)
        self.assertNotIn("deepseek-v4-pro", output)
        self.assertIn("does not accept --model", captured.getvalue())

    def test_start_manager_forwards_model_to_start_worker(self) -> None:
        calls: list[dict[str, object]] = []

        def fake_start_worker(state, results_dir, serve_timeout, **kwargs):
            calls.append(dict(kwargs))
            state.session_id = "session-model"

        originals = (
            pipeline.start_worker,
            pipeline.find_free_port,
            pipeline.kill_port_listeners,
            pipeline.close_terminal,
            pipeline.append_log,
        )
        pipeline.start_worker = fake_start_worker  # type: ignore[assignment]
        pipeline.find_free_port = lambda start: 3999  # type: ignore[assignment]
        pipeline.kill_port_listeners = lambda port: None  # type: ignore[assignment]
        pipeline.close_terminal = lambda process: None  # type: ignore[assignment]
        pipeline.append_log = lambda path, text: None  # type: ignore[assignment]
        try:
            with tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                manager_dir = root / "Manager"
                manager_dir.mkdir()
                thread = ManagerThread.new_run(manager_dir)
                init.start_manager(root, "request", 1.0, thread=thread, model=V4_PRO)
                self.assertEqual(calls[-1]["model"], V4_PRO)
        finally:
            (
                pipeline.start_worker,
                pipeline.find_free_port,
                pipeline.kill_port_listeners,
                pipeline.close_terminal,
                pipeline.append_log,
            ) = originals

    def test_cli_help_lists_the_model_option(self) -> None:
        for script in ("init.py", "pipeline.py"):
            result = subprocess.run(
                [sys.executable, str(ROOT / script), "--help"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("--model", result.stdout, script)


@unittest.skipUnless(
    os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"),
    "needs a graphical display for Tk",
)
class GuiBrandingTests(unittest.TestCase):
    def setUp(self) -> None:
        import cereal_box_gui

        self.gui = cereal_box_gui
        self.temp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp.name)
        (self.workspace / "init.py").write_text("# placeholder\n", encoding="utf-8")
        (self.workspace / "pipeline.py").write_text("# placeholder\n", encoding="utf-8")
        self.key_patch = mock.patch.object(
            cereal_box_gui.apikey_store,
            "key_status",
            return_value={
                "configured": True,
                "source": "test",
                "masked": "sk-••••test",
                "writable": True,
                "path": "/tmp/test-credentials.yaml",
            },
        )
        self.key_patch.start()

    def tearDown(self) -> None:
        self.key_patch.stop()
        self.temp.cleanup()

    def _app(self):
        app = self.gui.CerealBoxStation(self.workspace, self.workspace / "init.py")
        app.root.withdraw()
        self.addCleanup(lambda: self._destroy(app))
        return app

    @staticmethod
    def _destroy(app) -> None:
        try:
            app.root.destroy()
        except Exception:
            pass

    @staticmethod
    def _label_texts(widget) -> list[str]:
        texts: list[str] = []
        try:
            text = widget.cget("text")
        except Exception:
            text = ""
        if text:
            texts.append(str(text))
        for child in widget.winfo_children():
            texts.extend(GuiBrandingTests._label_texts(child))
        return texts

    def test_selector_and_disclaimers_are_visible(self) -> None:
        app = self._app()
        labels = self._label_texts(app.root)
        self.assertTrue(
            any("not affiliated with DeepSeek" in text for text in labels),
            "the footer disclaimer must be visible",
        )
        self.assertEqual(app.model_var.get(), deepseek_models.DEFAULT_LABEL)
        self.assertIn(
            deepseek_models.display_for(V4_PRO),
            tuple(app.model_combo.cget("values")),
        )
        self.assertIsNotNone(app.deepseek_logo, "the DeepSeek wordmark should load")

        app.model_var.set(deepseek_models.display_for(V4_PRO))
        app._on_model_selected()
        self.assertIn("DeepSeek-V4-Pro", app.model_note.cget("text"))

    def test_selected_model_is_passed_to_init(self) -> None:
        captured: list[list[str]] = []

        class FakeProcess:
            def __init__(self, command, **kwargs):
                captured.append(command)
                self.stdout = iter(())
                self.returncode = 0

            def poll(self):
                return 0

            def wait(self):
                return 0

        app = self._app()
        app.request_text.insert("1.0", "model wiring test")
        app.model_var.set(deepseek_models.display_for(V4_PRO))
        with mock.patch.object(self.gui.subprocess, "Popen", FakeProcess):
            app.start_run()
        self.assertTrue(captured, "start_run should launch init.py")
        command = captured[0]
        self.assertIn("--model", command)
        self.assertEqual(command[command.index("--model") + 1], V4_PRO)


if __name__ == "__main__":
    unittest.main(verbosity=2)
