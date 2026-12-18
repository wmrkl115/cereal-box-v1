#!/usr/bin/env python3
"""Verification for the clean-worker-folder safeguard in pipeline.py."""
from __future__ import annotations

import importlib.util
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
PIPELINE = ROOT / "pipeline.py"
spec = importlib.util.spec_from_file_location("cereal_pipeline", PIPELINE)
pipeline = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = pipeline
assert spec.loader is not None
spec.loader.exec_module(pipeline)


def test_clean_helper() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        worker = root / "worker-1"
        worker.mkdir()
        (worker / "log.txt").write_text("old log\n", encoding="utf-8")
        (worker / "web.log").write_text("old url\n", encoding="utf-8")
        (worker / "audit.md").write_text("stale\n", encoding="utf-8")
        (worker / "todo.cpp").write_text("stale\n", encoding="utf-8")
        (worker / "tests" / "nested").mkdir(parents=True)
        (worker / "tests" / "nested" / "keepout.txt").write_text("stale\n", encoding="utf-8")
        outside = root / "outside.txt"
        outside.write_text("do not delete\n", encoding="utf-8")
        (worker / "outside-link").symlink_to(outside)

        removed = pipeline.clean_worker_directory(worker)

        assert removed == ["audit.md", "outside-link", "tests", "todo.cpp"], removed
        assert sorted(p.name for p in worker.iterdir()) == ["log.txt", "web.log"]
        assert (worker / "log.txt").read_text(encoding="utf-8") == "old log\n"
        assert outside.read_text(encoding="utf-8") == "do not delete\n"
        try:
            pipeline.clean_worker_directory(root / "not-a-worker")
        except RuntimeError:
            pass
        else:
            raise AssertionError("non-worker directory was not rejected")
    print("PASS test_clean_helper")


def test_start_worker_cleans_before_launch() -> None:
    calls: list[str] = []

    class FakeClient:
        def __init__(self, url: str) -> None:
            calls.append(f"client:{url}")

        def create_session(self, directory: Path) -> str:
            calls.append(f"create_session:{directory.name}")
            return "session-test"

        def set_permission(self, session_id: str) -> None:
            calls.append(f"set_permission:{session_id}")

    original = (pipeline.launch_terminal, pipeline.wait_for_dsh_url, pipeline.DSHClient)
    try:
        pipeline.launch_terminal = lambda title, command: calls.append("launch_terminal")  # type: ignore[assignment]
        def fake_wait(path: Path, timeout: float) -> str:
            path.write_text("dsh web: http://127.0.0.1:3999/?token=test\n", encoding="utf-8")
            return "http://127.0.0.1:3999/?token=test"

        pipeline.wait_for_dsh_url = fake_wait  # type: ignore[assignment]
        pipeline.DSHClient = FakeClient  # type: ignore[assignment]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker = root / "worker-2"
            worker.mkdir()
            (worker / "log.txt").write_text("previous\n", encoding="utf-8")
            (worker / "web.log").write_text("previous\n", encoding="utf-8")
            (worker / "password.py").write_text("stale\n", encoding="utf-8")
            results = root / "work-results" / "work"
            results.mkdir(parents=True)
            state = pipeline.WorkerState(
                name="worker-2",
                directory=worker,
                port=3999,
                command="test command",
                clean_worker_dir=True,
            )
            pipeline.start_worker(state, results, serve_timeout=1)
            assert not (worker / "password.py").exists()
            assert sorted(p.name for p in worker.iterdir()) == ["log.txt", "web.log"]
            log = (worker / "log.txt").read_text(encoding="utf-8")
            assert "CLEAN: removed stale worker files: password.py" in log, log
            assert "RUN START" in log and log.startswith("previous\n")
            assert calls == [
                "launch_terminal",
                "client:http://127.0.0.1:3999/?token=test",
                "create_session:worker-2",
                "set_permission:session-test",
            ], calls
    finally:
        pipeline.launch_terminal, pipeline.wait_for_dsh_url, pipeline.DSHClient = original
    print("PASS test_start_worker_cleans_before_launch")


if __name__ == "__main__":
    test_clean_helper()
    test_start_worker_cleans_before_launch()
