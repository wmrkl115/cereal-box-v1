#!/usr/bin/env python3
"""Fake init.py used by gui_smoke.py to drive the station with canned events."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

PREFIX = "@@CEREALBOX_EVENT@@ "


def emit(event: str, **fields: object) -> None:
    payload = {"event": event, "source": "init", "ts": time.time()}
    payload.update(fields)
    print(PREFIX + json.dumps(payload), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--events", action="store_true")
    parser.add_argument("--request-file", type=Path)
    parser.add_argument("--progress-interval", type=float, default=0)
    parser.add_argument("--reuse-manager-thread", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--timeout", type=float, default=1)
    parser.add_argument("--serve-timeout", type=float, default=1)
    parser.add_argument("--manager-timeout", type=float, default=1)
    parser.add_argument("--max-parallel", type=int, default=3)
    parser.add_argument("--max-actions", type=int, default=60)
    parser.add_argument("--max-read-image", type=int, default=3)
    parser.add_argument("--max-web-search", type=int, default=8)
    parser.add_argument("--max-web-fetch", type=int, default=6)
    parser.add_argument("--max-heavy-artifacts", type=int, default=4)
    parser.add_argument("--max-tokens", type=int, default=8_000_000)
    parser.add_argument("--total-budget-mode", default="cost")
    parser.add_argument("--total-budget", type=float, default=5.0)
    parser.add_argument("--budget-currency", default="USD")
    parser.add_argument("--cny-rate", type=float, default=7.2)
    parser.add_argument("--confirm-mode", action="store_true")
    parser.add_argument("--model", default="")
    args = parser.parse_args()
    request = args.request_file.read_text(encoding="utf-8") if args.request_file else "no request"
    root = args.root
    emit("run_started", root=str(root), reuse_manager_thread=False, reused_thread=False,
         progress_interval=args.progress_interval, events=True)
    time.sleep(0.05)
    emit("manager_ready", port=3999, session_id="session-manager-smoke-1234",
         log_path=str(root / "Manager" / "managerlog.txt"),
         thread_state=str(root / "Manager" / "manager-thread.json"))
    emit("manager_prompt", label="TRIAGE-1")
    time.sleep(0.05)
    jobs = [
        {"worker": "worker-1", "command": "write smoke.txt"},
        {"worker": "worker-2", "command": "write notes.md"},
    ]
    plan = {"work_name": "smoke-work", "summary": "run two smoke workers", "jobs": jobs}
    emit("manager_answer", label="TRIAGE-1", text=json.dumps(plan))
    emit("plan", work_name="smoke-work", summary="run two smoke workers", agent_count=2,
         reason="", jobs=jobs)
    results_dir = root / "work-results" / "smoke-work"
    results_dir.mkdir(parents=True, exist_ok=True)
    emit("pipeline_launching", work_name="smoke-work", results_dir=str(results_dir), agent_count=2)
    emit("pipeline_started", work_name="smoke-work", results_dir=str(results_dir), agent_count=2,
         root=str(root), workers=[
             {"worker": "worker-1", "command": "write smoke.txt", "port": 3082, "directory": str(root / "worker-1")},
             {"worker": "worker-2", "command": "write notes.md", "port": 3083, "directory": str(root / "worker-2")},
         ])
    for index, (worker, command, filename) in enumerate(
        [("worker-1", "write smoke.txt", "smoke.txt"), ("worker-2", "write notes.md", "notes.md")], start=1
    ):
        emit("worker_starting", source="pipeline", worker=worker, port=3080 + index,
             command=command, directory=str(root / worker))
        time.sleep(0.03)
        emit("worker_ready", source="pipeline", worker=worker, port=3080 + index,
             session_id=f"session-{worker}-abcdef", directory=str(root / worker))
        emit("worker_action", source="pipeline", worker=worker, action=f"Write({filename})")
        time.sleep(0.03)
        (results_dir / filename).write_text(f"smoke result from {worker}\n", encoding="utf-8")
        emit("worker_status", source="pipeline", worker=worker, status="completed", error="")
        emit("worker_collected", source="pipeline", worker=worker, files=[filename],
             results_dir=str(results_dir))
        if index == 1:
            emit("manager_prompt", label="PROGRESS-1")
            emit("manager_answer", label="PROGRESS-1",
                 text="worker-1 finished smoke.txt while worker-2 is still writing notes.md.")
    (results_dir / "summary.json").write_text(
        json.dumps({"work_name": "smoke-work", "results_dir": str(results_dir), "agents": []}),
        encoding="utf-8",
    )
    emit("pipeline_finished", source="pipeline", exit_code=0, work_name="smoke-work",
         results_dir=str(results_dir), states=[
             {"worker": "worker-1", "status": "completed", "error": "", "session_id": "session-worker-1-abcdef",
              "port": 3081, "collected": ["smoke.txt"], "command": "write smoke.txt"},
             {"worker": "worker-2", "status": "completed", "error": "", "session_id": "session-worker-2-abcdef",
              "port": 3082, "collected": ["notes.md"], "command": "write notes.md"},
         ])
    emit("pipeline_exit", exit_code=0, work_name="smoke-work", results_dir=str(results_dir))
    emit("manager_prompt", label="FINAL BRIEFING")
    briefing = "- smoke.txt and notes.md were produced.\n- Results are in work-results/smoke-work."
    emit("manager_answer", label="FINAL BRIEFING", text=briefing)
    emit("briefing", text=briefing, work_name="smoke-work", results_dir=str(results_dir),
         result_files=["notes.md (28 bytes)", "smoke.txt (27 bytes)"], exit_code=0)
    emit("done", exit_code=0, work_name="smoke-work", results_dir=str(results_dir),
         result_files=["notes.md (28 bytes)", "smoke.txt (27 bytes)"])
    print("[Manager] finished smoke run", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
