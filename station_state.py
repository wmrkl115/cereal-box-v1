#!/usr/bin/env python3
"""Pure state model for the Cereal Box one-station GUI.

``StationState`` consumes the structured event stream from ``init.py`` and
``pipeline.py`` and exposes everything the window draws: phase, Manager
details, plan, workers, live Manager reports, final briefing, results and
errors.  It has no Tk dependency, so it is fully unit-testable.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any


_ACTIVE = {"starting", "running"}
_FAILED = {"failed", "timeout", "stopped"}


class StationState:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.reset("")

    # ------------------------------------------------------------------ reset
    def reset(self, request: str) -> None:
        self.request = request
        self.running = False
        self.phase = "idle"
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.last_event_ts: float | None = None
        self.events_count = 0
        self.manager: dict[str, Any] = {
            "status": "idle",
            "session_id": "",
            "port": None,
            "log_path": "",
            "thread_state": "",
        }
        self.plan: dict[str, Any] | None = None
        self.workers: dict[str, dict[str, Any]] = {}
        self.reports: list[dict[str, Any]] = []
        self.briefing_text = ""
        self.results_dir = ""
        self.result_files: list[str] = []
        self.work_name = ""
        self.exit_code: int | None = None
        self.error = ""
        self.confirm_request: dict[str, Any] | None = None
        self.aborted = False
        self.last_triage_error = ""

    def begin(self, request: str) -> None:
        self.reset(request)
        self.running = True
        self.phase = "starting"
        self.started_at = time.time()

    # ----------------------------------------------------------------- events
    def apply_event(self, event: dict[str, Any]) -> None:
        kind = event.get("event")
        now = float(event.get("ts") or time.time())
        self.last_event_ts = now
        self.events_count += 1
        if str(kind or "").startswith("worker_") and event.get("worker") == "Manager":
            return
        if kind == "run_started":
            self.phase = "manager"
            self.manager["status"] = "starting"
        elif kind == "manager_ready":
            self.phase = "triage"
            self.manager.update(
                status="ready",
                session_id=str(event.get("session_id", "")),
                port=event.get("port"),
                log_path=str(event.get("log_path", "")),
                thread_state=str(event.get("thread_state", "")),
            )
        elif kind == "manager_prompt":
            label = str(event.get("label", ""))
            if label.startswith("TRIAGE"):
                self.manager["status"] = "triaging"
                self.phase = "triage"
            elif label.startswith("PROGRESS"):
                self.manager["status"] = "reporting"
            elif label == "FINAL BRIEFING":
                self.manager["status"] = "briefing"
                self.phase = "briefing"
        elif kind == "manager_answer":
            label = str(event.get("label", ""))
            text = str(event.get("text", ""))
            if label.startswith("TRIAGE"):
                self.manager["status"] = "ready"
            elif label.startswith("PROGRESS"):
                self.manager["status"] = "running"
                self._add_report("progress", label, text)
            elif label == "FINAL BRIEFING":
                self.manager["status"] = "done"
                self.briefing_text = text
        elif kind == "triage_rejected":
            self.last_triage_error = str(event.get("error", ""))
            self._add_report(
                "warning",
                f"TRIAGE-{event.get('attempt', '?')}",
                f"Manager triage was not usable: {self.last_triage_error}. Asking again.",
            )
        elif kind == "plan":
            self._apply_plan(event)
        elif kind == "confirm_agents":
            self.confirm_request = dict(event)
        elif kind == "agents_confirmed":
            self.confirm_request = None
            self._add_report("info", "USER", f"Confirmed {event.get('count', '?')}-agent plan.")
        elif kind == "agents_aborted":
            self.confirm_request = None
            self.aborted = True
            self._add_report("warning", "USER", "Aborted the plan; no workers were started.")
        elif kind == "pipeline_launching":
            self.phase = "workers"
            self.work_name = str(event.get("work_name", self.work_name))
            self.results_dir = str(event.get("results_dir", self.results_dir))
        elif kind == "pipeline_started":
            self.phase = "workers"
            self.work_name = str(event.get("work_name", self.work_name))
            self.results_dir = str(event.get("results_dir", self.results_dir))
            for item in event.get("workers", []) or []:
                name = str(item.get("worker", ""))
                if name:
                    worker = self._worker(name)
                    worker.update(
                        command=str(item.get("command", worker.get("command", ""))),
                        port=item.get("port", worker.get("port")),
                        directory=str(item.get("directory", worker.get("directory", ""))),
                    )
        elif kind == "worker_starting":
            worker = self._worker(str(event.get("worker", "worker-?")))
            worker.update(
                status="starting",
                command=str(event.get("command", worker.get("command", ""))),
                port=event.get("port", worker.get("port")),
                directory=str(event.get("directory", worker.get("directory", ""))),
            )
        elif kind == "worker_ready":
            worker = self._worker(str(event.get("worker", "worker-?")))
            worker.update(
                status="running",
                session_id=str(event.get("session_id", "")),
                port=event.get("port", worker.get("port")),
            )
        elif kind == "worker_action":
            worker = self._worker(str(event.get("worker", "worker-?")))
            action = str(event.get("action", ""))
            if worker["status"] in {"pending", "starting"}:
                worker["status"] = "running"
            worker["actions"].append(action)
            worker["action_count"] = int(worker.get("action_count", 0)) + 1
            worker["last_action"] = action
        elif kind == "worker_pending":
            worker = self._worker(str(event.get("worker", "worker-?")))
            worker["last_action"] = str(event.get("note", "waiting for user interaction"))
        elif kind == "worker_usage":
            worker = self._worker(str(event.get("worker", "worker-?")))
            worker["token_total"] = int(event.get("tokens", worker.get("token_total", 0)) or 0)
            worker["cache_read_total"] = int(
                event.get("cache_read", worker.get("cache_read_total", 0)) or 0
            )
        elif kind == "worker_status":
            worker = self._worker(str(event.get("worker", "worker-?")))
            worker["status"] = str(event.get("status", worker.get("status", "")))
            worker["error"] = str(event.get("error", ""))
            if worker["status"] in _FAILED:
                self._add_report(
                    "warning",
                    worker["name"].upper(),
                    f"{worker['name']} ended with {worker['status']}"
                    + (f": {worker['error']}" if worker["error"] else "."),
                )
        elif kind == "worker_collected":
            worker = self._worker(str(event.get("worker", "worker-?")))
            worker["collected"] = list(event.get("files", []) or [])
        elif kind == "pipeline_finished":
            if event.get("work_name"):
                self.work_name = str(event["work_name"])
            if event.get("results_dir"):
                self.results_dir = str(event["results_dir"])
            for item in event.get("states", []) or []:
                name = str(item.get("worker", ""))
                if not name:
                    continue
                worker = self._worker(name)
                worker["status"] = str(item.get("status", worker["status"]))
                worker["error"] = str(item.get("error", worker.get("error", "")))
                worker["session_id"] = str(item.get("session_id", worker.get("session_id", "")))
                worker["port"] = item.get("port", worker.get("port"))
                worker["collected"] = list(item.get("collected", worker.get("collected", [])))
                worker["command"] = str(item.get("command", worker.get("command", "")))
            if event.get("error"):
                self.error = str(event["error"])
        elif kind == "pipeline_exit":
            self.exit_code = event.get("exit_code")
            self.phase = "briefing"
        elif kind == "briefing":
            self.briefing_text = str(event.get("text", ""))
            self.work_name = str(event.get("work_name", self.work_name))
            self.results_dir = str(event.get("results_dir", self.results_dir))
            self.result_files = list(event.get("result_files", []) or [])
            if event.get("exit_code") is not None:
                self.exit_code = event.get("exit_code")
            self.phase = "briefing"
        elif kind == "done":
            self.running = False
            self.finished_at = now
            if event.get("exit_code") is not None:
                self.exit_code = event.get("exit_code")
            if event.get("work_name"):
                self.work_name = str(event["work_name"])
            if event.get("results_dir"):
                self.results_dir = str(event["results_dir"])
            if event.get("result_files") is not None:
                self.result_files = list(event.get("result_files", []) or [])
            if event.get("aborted"):
                self.aborted = True
            if event.get("error"):
                self.error = str(event["error"])
            if self.aborted:
                self.phase = "aborted"
            elif self.error or (self.exit_code not in (None, 0)):
                self.phase = "done_with_errors"
            else:
                self.phase = "done"
            self.manager["status"] = "closed" if self.manager["status"] != "idle" else "idle"
        elif kind == "error":
            self.error = str(event.get("message", "unknown error"))
            self._add_report("error", "ERROR", self.error)
        elif kind == "manager_progress_error":
            self._add_report(
                "warning",
                str(event.get("label", "PROGRESS")),
                f"Live Manager update failed: {event.get('error', 'unknown error')}",
            )

    # --------------------------------------------------------------- helpers
    def _worker(self, name: str) -> dict[str, Any]:
        if name not in self.workers:
            self.workers[name] = {
                "name": name,
                "status": "pending",
                "command": "",
                "port": None,
                "session_id": "",
                "directory": "",
                "actions": [],
                "action_count": 0,
                "token_total": 0,
                "cache_read_total": 0,
                "last_action": "",
                "error": "",
                "collected": [],
            }
        return self.workers[name]

    def _add_report(self, kind: str, label: str, text: str) -> None:
        self.reports.append(
            {"kind": kind, "label": label, "text": text, "ts": time.time()}
        )

    def _apply_plan(self, event: dict[str, Any]) -> None:
        jobs = event.get("jobs", []) or []
        self.plan = {
            "work_name": str(event.get("work_name", "")),
            "summary": str(event.get("summary", "")),
            "agent_count": int(event.get("agent_count", len(jobs))),
            "reason": str(event.get("reason", "")),
            "jobs": [dict(job) for job in jobs],
        }
        self.work_name = self.plan["work_name"]
        for job in self.plan["jobs"]:
            name = str(job.get("worker", ""))
            if not name:
                continue
            worker = self._worker(name)
            worker["command"] = str(job.get("command", ""))
        summary = self.plan["summary"]
        count = self.plan["agent_count"]
        reason = self.plan["reason"]
        text = f"{count} worker(s) planned" + (f" — {summary}" if summary else "")
        if reason:
            text += f"\nReason for >{5} agents: {reason}"
        self._add_report("plan", "PLAN", text)
        self.phase = "planned"
        self.manager["status"] = "plan ready"

    # --------------------------------------------------------------- derived
    def sorted_workers(self) -> list[dict[str, Any]]:
        def sort_key(name: str) -> tuple[int, str]:
            match = re.search(r"(\d+)$", name)
            return (int(match.group(1)) if match else 10**9, name)

        return [self.workers[name] for name in sorted(self.workers, key=sort_key)]

    def counts(self) -> dict[str, int]:
        workers = list(self.workers.values())
        active = sum(1 for w in workers if w["status"] in _ACTIVE)
        completed = sum(1 for w in workers if w["status"] == "completed")
        failed = sum(1 for w in workers if w["status"] in _FAILED)
        pending = sum(
            1 for w in workers if w["status"] not in _ACTIVE and w["status"] != "completed" and w["status"] not in _FAILED
        )
        return {
            "total": len(workers),
            "active": active,
            "completed": completed,
            "failed": failed,
            "pending": pending,
        }

    @property
    def elapsed(self) -> float:
        if self.started_at is None:
            return 0.0
        end = self.finished_at if self.finished_at is not None else time.time()
        return max(0.0, end - self.started_at)

    def phase_label(self) -> str:
        labels = {
            "idle": "Idle — waiting for a request",
            "starting": "Starting…",
            "manager": "Starting Cereal Box…",
            "triage": "Manager is planning the work…",
            "planned": "Plan ready",
            "workers": "Workers are running…",
            "briefing": "Manager is writing the final briefing…",
            "done": "Done — results are ready",
            "done_with_errors": "Finished with errors",
            "aborted": "Aborted — no workers were started",
            "error": "Error",
        }
        return labels.get(self.phase, self.phase)
