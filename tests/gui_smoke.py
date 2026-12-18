#!/usr/bin/env python3
"""Drive the real Tk station window against a canned event stream.

Run with a graphical display available (this host has DISPLAY=:0).  The window
is withdrawn, a run is started through the real GUI code path, and the state,
worker cards, Manager feed, briefing and result links are checked.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP gui_smoke: no graphical display available")
    raise SystemExit(0)

import cereal_box_gui  # noqa: E402

cereal_box_gui.apikey_store.key_status = lambda *a, **k: {  # type: ignore[assignment]
    "configured": True,
    "source": "test",
    "masked": "sk-••••test",
    "writable": True,
    "path": "/tmp/test-credentials.yaml",
}


def main() -> int:
    with tempfile.TemporaryDirectory() as temp:
        workspace = Path(temp)
        shutil.copy(ROOT / "tests" / "fake_init.py", workspace / "init.py")
        (workspace / "init.py").chmod(0o755)
        (workspace / "pipeline.py").write_text("# placeholder for the workspace check\n", encoding="utf-8")
        app = cereal_box_gui.CerealBoxStation(workspace, workspace / "init.py")
        app.root.withdraw()
        try:
            app.request_text.insert("1.0", "smoke test request")
            app.interval_var.set("0")
            app.start_run()
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                app.root.update()
                if app.process is None and not app.state.running and app.state.events_count:
                    break
                time.sleep(0.02)
            app.root.update()
            state = app.state
            assert state.phase == "done", f"unexpected phase {state.phase!r}, error={state.error!r}"
            assert state.work_name == "smoke-work", state.work_name
            assert state.briefing_text.startswith("- smoke.txt"), state.briefing_text
            assert app.files_list.size() >= 2, app.files_list.size()
            assert app.worker_widgets and set(app.worker_widgets) == {"worker-1", "worker-2"}
            for name in ("worker-1", "worker-2"):
                assert app.worker_widgets[name]["badge"].cget("text") == "completed"
            feed = app.manager_text.get("1.0", "end")
            assert "PROGRESS-1" in feed, feed
            assert "worker-1 finished smoke.txt" in feed, feed
            assert "PLAN" in feed, feed
            briefing_widget = app.briefing_text.get("1.0", "end")
            assert "smoke.txt and notes.md" in briefing_widget, briefing_widget
            assert app.metric_labels["completed"].cget("text") == "2"
            assert app.metric_labels["phase"].cget("text") == "Done"
            assert app.results_path_label.cget("text") == str(workspace / "work-results" / "smoke-work")
            assert str(app.run_button.cget("state")) == "normal"
            assert str(app.stop_button.cget("state")) == "disabled"
            raw = "".join(app.log_lines)
            assert "managerlog.txt" not in raw or "finished smoke run" in raw
            print("PASS gui_smoke: real Tk station consumed events, updated workflow, feed, briefing and results")
            print(f"  final phase: {state.phase}")
            print(f"  workers: {[(w['name'], w['status']) for w in state.sorted_workers()]}")
            print(f"  manager reports: {[r['label'] for r in state.reports]}")
            print(f"  result files in list: {app.files_list.size()}")
        finally:
            try:
                app.root.destroy()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
