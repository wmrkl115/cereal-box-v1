#!/usr/bin/env python3
"""Manager-fronted entry point for the Cereal Box multi-worker pipeline.

The manager DSH agent receives the user's full request, splits it into
independent jobs, and supplies the work name and per-worker commands to
``pipeline.py``. After the workers finish, the manager summarizes the results.

The station GUI runs this script with ``--events --request-file``; structured
events are written to stdout with a stable prefix (see ``cereal_events.py``)
and the Manager is asked for short live progress updates while workers run.
"""

from __future__ import annotations

import argparse
import json
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterable

import pipeline
import deepseek_models
from cereal_events import emit_event, parse_event_line, set_event_mode
from manager_thread import ManagerThread, ManagerThreadError


MANAGER_FOLDER = "Manager"
MANAGER_LOG = "managerlog.txt"
AGENT_COUNT_REASON_FIELD = "agent_count_reason"
MAX_LIVE_PROGRESS_UPDATES = 10
WORK_SUMMARY_LABEL = "WORK SUMMARY"
WORK_SUMMARY_FILE = "work-summary.md"
SUMMARY_TEXT_SUFFIXES = {
    ".csv",
    ".htm",
    ".html",
    ".json",
    ".jsonl",
    ".log",
    ".md",
    ".py",
    ".rst",
    ".tsv",
    ".txt",
    ".yaml",
    ".yml",
}


def ask_request() -> str:
    print("Enter the overall request. Finish with a line containing only EOF (or Ctrl-D).\n")
    lines: list[str] = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if line.strip() == "EOF":
            break
        lines.append(line)
    request = "\n".join(lines).strip()
    if not request:
        raise SystemExit("No request entered; cancelled.")
    return request


def read_request_file(path: Path) -> str:
    text = path.expanduser().read_text(encoding="utf-8").strip()
    if not text:
        raise SystemExit("The request file is empty; cancelled.")
    return text


def extract_json_object(text: str) -> dict[str, Any]:
    candidates: list[str] = []
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if fenced:
        candidates.append(fenced.group(1).strip())
    candidates.append(text.strip())
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    for start, char in enumerate(text):
        if char != "{":
            continue
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(text)):
            current = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif current == "\\":
                    escaped = True
                elif current == '"':
                    in_string = False
                continue
            if current == '"':
                in_string = True
            elif current == "{":
                depth += 1
            elif current == "}":
                depth -= 1
                if depth == 0:
                    try:
                        value = json.loads(text[start:index + 1])
                    except json.JSONDecodeError:
                        break
                    if isinstance(value, dict):
                        return value
                    break
    raise ValueError("manager answer did not contain a JSON object")


def parse_triage(answer: str) -> tuple[str, str, list[str], str]:
    data = extract_json_object(answer)
    work_name = data.get("work_name")
    if not isinstance(work_name, str) or not work_name.strip():
        raise ValueError('missing non-empty "work_name"')
    jobs = data.get("jobs")
    if jobs is None:
        jobs = data.get("agents")
    if not isinstance(jobs, list) or not jobs:
        raise ValueError('"jobs" must be a non-empty array')
    commands: list[str] = []
    for index, job in enumerate(jobs, start=1):
        if isinstance(job, str):
            command = job
        elif isinstance(job, dict):
            command = job.get("command") or job.get("task") or job.get("instruction")
        else:
            command = None
        if not isinstance(command, str) or not command.strip():
            raise ValueError(f'job {index} has no non-empty "command"')
        commands.append(re.sub(r"\s+", " ", command).strip())
    if len(commands) > pipeline.MAX_AGENTS_HARD:
        raise ValueError(
            f"{len(commands)} agents were requested in one go, which exceeds the hard maximum "
            f"of {pipeline.MAX_AGENTS_HARD}; split the request into smaller runs"
        )
    summary = data.get("summary")
    reason_value = data.get(AGENT_COUNT_REASON_FIELD)
    reason = re.sub(r"\s+", " ", reason_value).strip() if isinstance(reason_value, str) else ""
    if len(commands) > pipeline.MAX_AGENTS_BEFORE_WARNING and not reason:
        raise ValueError(
            f"{len(commands)} agents were requested in one go, which is more than "
            f"{pipeline.MAX_AGENTS_BEFORE_WARNING}; include a non-empty "
            f'"{AGENT_COUNT_REASON_FIELD}" explaining why more than '
            f"{pipeline.MAX_AGENTS_BEFORE_WARNING} agents are needed"
        )
    return work_name.strip(), str(summary or "").strip(), commands, reason


def confirm_manager_agent_count(
    agent_count: int,
    reason: str,
    *,
    input_func=input,
    print_func=print,
) -> bool:
    """Warn the user about a Manager plan with more than five agents."""
    return pipeline.confirm_agent_count(
        agent_count,
        reason,
        context="Manager triage plan",
        input_func=input_func,
        print_func=print_func,
    )


def confirm_manager_agent_count_events(agent_count: int, reason: str) -> bool:
    """Ask the station GUI (via an event) to confirm a >5-agent plan.

    The GUI writes ``yes`` or ``no`` as one line on this process's stdin.
    EOF or anything other than an explicit yes aborts, matching the terminal
    guard's safe default.
    """
    message = pipeline.agent_count_warning(agent_count, reason, "Manager triage plan")
    emit_event("confirm_agents", count=agent_count, reason=reason, message=message)
    try:
        answer = sys.stdin.readline()
    except Exception:
        return False
    return answer.strip().lower() in {"y", "yes", "proceed"}


def unique_work_name(root: Path, raw: str) -> str:
    name = re.sub(r"[^a-z0-9._-]+", "-", raw.strip().lower()).strip(".-_")[:60] or "work"
    candidate = name
    suffix = 2
    while (root / "work-results" / candidate).exists():
        candidate = f"{name}-{suffix}"
        suffix += 1
    return candidate


def triage_prompt(request: str, root: Path) -> str:
    return f"""You are the Cereal Box manager for a multi-worker DeepSeek Harness pipeline.
Do not execute the request. Do not call tools. Triage only.

User request:
<<<
{request}
>>>

Split the request into independent, concrete jobs for separate worker agents. Each worker has its own current directory; results are collected under {root}/work-results/<work-name>/.

Return ONLY one JSON object with this shape:
{{"work_name": "lowercase-slug", "summary": "one-sentence plan", "jobs": [{{"worker": "worker-1", "command": "single-line instruction"}}]}}

Rules:
- work_name: 3-60 lowercase letters, digits, or hyphens.
- Use multiple workers when the request has independent parts; use one only if truly atomic.
- Prefer at most {pipeline.MAX_AGENTS_BEFORE_WARNING} workers. If more than {pipeline.MAX_AGENTS_BEFORE_WARNING} jobs are genuinely necessary, you MUST include a non-empty "agent_count_reason" string explaining why, and the user will be asked to confirm before any workers start.
- Never request more than {pipeline.MAX_AGENTS_HARD} workers; that is a hard limit and larger plans are rejected.
- Keep each worker's job narrow. Separate research from integration so integration can run after research files exist.
- Every command must be self-contained: workers do not see this conversation or each other's work.
- Keep every command on one line.
- Return no Markdown fences and no text outside the JSON object.
"""


def confirmation_prompt(request: str) -> str:
    """Ask the Manager to reflect the request back before any work starts."""
    return f"""You are the Cereal Box manager for a multi-worker DeepSeek Harness pipeline.
Do not execute the request. Do not call tools. Do not plan workers yet.

The user wrote this command:
<<<
{request}
>>>

In 2-4 short plain-text sentences, reflect back what you understand the user
wants. Name the concrete deliverables, any important constraints, and any
assumption or ambiguity the user should confirm. Do not add Markdown, do not
invent requirements, and do not start or change any work.
"""


def confirmation_accepted(answer: str) -> bool:
    """Return True only for an explicit positive confirmation."""
    return answer.strip().lower() in {"y", "yes", "confirm", "run", "ok", "proceed"}


def retry_prompt(error: str) -> str:
    return (
        f"Your previous answer was not usable: {error}. "
        "Return only one valid JSON object with the same schema as before. "
        f"If you request more than {pipeline.MAX_AGENTS_BEFORE_WARNING} jobs you must include a "
        f'non-empty "{AGENT_COUNT_REASON_FIELD}" explaining why. '
        "No Markdown and no commentary."
    )


def briefing_prompt(
    exit_code: int,
    work_name: str,
    results_dir: Path,
    result_files: list[str],
    summary_text: str,
    output_tail: str,
) -> str:
    files = "\n".join(f"- {item}" for item in result_files) or "- (none)"
    summary = summary_text.strip() or "(summary.json was not written)"
    return f"""The worker pipeline has finished.

Work name: {work_name}
Results folder: {results_dir}
Pipeline exit code: {exit_code}
Collected files:
{files}

summary.json:
{summary}

Pipeline output tail:
{output_tail}

All worker DSH servers, terminal windows, and Chrome tabs were closed automatically by the pipeline.

Brief the user now in at most 8 concise bullets: what was accomplished, where the results are, any failed or incomplete jobs, and any important caveat. Do not call tools or start more work. Do not return JSON.
"""


def progress_prompt(snapshot: dict[str, Any]) -> str:
    """Prompt the Manager for a short live progress update."""
    workers = snapshot.get("workers", {})
    lines: list[str] = []
    for name in sorted(workers):
        info = workers[name]
        status = info.get("status", "pending")
        actions = info.get("actions", [])
        last = actions[-1] if actions else "(no tool action yet)"
        lines.append(
            f"- {name}: status={status}; tool_actions={info.get('action_count', 0)}; "
            f"last_action={last!r}"
            + (f"; error={info.get('error')!r}" if info.get("error") else "")
        )
    worker_text = "\n".join(lines) or "- (workers are still starting)"
    plan = snapshot.get("plan_summary") or "(no plan summary)"
    return f"""You are the Cereal Box manager for a multi-worker DeepSeek Harness pipeline.
The workers are currently running. Give the user a very short live progress update.

Work name: {snapshot.get('work_name', '')}
Plan: {plan}
Elapsed: {snapshot.get('elapsed_seconds', 0):.0f}s
Workers:
{worker_text}

Rules:
- At most 2 short sentences, plain text (no JSON, no Markdown headings, no bullet list).
- Base the update only on this snapshot; do not invent results.
- Do not call tools and do not start or change any work.
- If all workers are done, say so briefly; the detailed briefing comes later.
"""


def _read_excerpt(path: Path, limit: int) -> str:
    """Read at most ``limit`` characters from a text result file."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            text = handle.read(limit + 1)
    except OSError:
        return ""
    text = text.strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def collect_works(
    root: Path,
    *,
    max_files: int = 4,
    excerpt_chars: int = 500,
) -> list[dict[str, Any]]:
    """Collect a compact, read-only digest of every folder under work-results.

    Only enough content is included to let the manager write a human summary:
    the work name, worker jobs/status, file names, and short excerpts from a
    few text files.  Missing or unreadable files are skipped, never invented.
    """
    results_root = root / "work-results"
    if not results_root.is_dir():
        return []
    try:
        directories = sorted(
            (
                entry
                for entry in results_root.iterdir()
                if entry.is_dir() and not entry.name.startswith(".")
            ),
            key=lambda entry: entry.name.lower(),
        )
    except OSError:
        return []

    works: list[dict[str, Any]] = []
    for directory in directories:
        summary_data: dict[str, Any] = {}
        summary_path = directory / "summary.json"
        if summary_path.is_file():
            try:
                loaded = json.loads(summary_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    summary_data = loaded
            except (OSError, json.JSONDecodeError):
                summary_data = {}

        agents = summary_data.get("agents")
        agents = agents if isinstance(agents, list) else []
        jobs: list[str] = []
        statuses: dict[str, int] = {}
        for agent in agents:
            if not isinstance(agent, dict):
                continue
            command = str(agent.get("command") or "").strip()
            if command:
                jobs.append(command.replace("\n", " ")[:240])
            status = str(agent.get("status") or "unknown")
            statuses[status] = statuses.get(status, 0) + 1

        try:
            entries = sorted(
                (
                    path
                    for path in directory.rglob("*")
                    if path.is_file()
                    and path.name != "summary.json"
                    and not any(part.startswith(".") for part in path.relative_to(directory).parts)
                ),
                key=lambda path: path.relative_to(directory).as_posix().lower(),
            )
        except OSError:
            entries = []

        file_names = [path.relative_to(directory).as_posix() for path in entries]
        excerpts: list[dict[str, str]] = []
        for path in entries:
            if len(excerpts) >= max_files:
                break
            if path.suffix.lower() not in SUMMARY_TEXT_SUFFIXES:
                continue
            excerpt = _read_excerpt(path, excerpt_chars)
            if excerpt:
                excerpts.append(
                    {
                        "file": path.relative_to(directory).as_posix(),
                        "text": excerpt,
                    }
                )

        works.append(
            {
                "name": str(summary_data.get("work_name") or directory.name),
                "folder": directory.name,
                "path": str(directory),
                "finished_at": str(summary_data.get("finished_at") or ""),
                "jobs": jobs,
                "statuses": statuses,
                "files": file_names,
                "excerpts": excerpts,
            }
        )
    return works


def summarize_prompt(root: Path, works: list[dict[str, Any]]) -> str:
    """Build the manager prompt that turns all collected works into plain prose."""
    blocks: list[str] = []
    for index, work in enumerate(works, start=1):
        lines = [f"Work {index}: {work['name']}"]
        lines.append(f"Folder: {work['path']}")
        if work.get("finished_at"):
            lines.append(f"Finished: {work['finished_at']}")
        if work.get("statuses"):
            status_text = ", ".join(
                f"{count} {status}" for status, count in sorted(work["statuses"].items())
            )
            lines.append(f"Worker status: {status_text}")
        jobs = work.get("jobs") or []
        if jobs:
            lines.append("What the workers were asked to do:")
            for job in jobs[:8]:
                lines.append(f"- {job}")
            if len(jobs) > 8:
                lines.append(f"- ({len(jobs) - 8} more jobs)")
        files = work.get("files") or []
        if files:
            shown = ", ".join(files[:25])
            if len(files) > 25:
                shown += f", … ({len(files) - 25} more)"
            lines.append(f"Result files: {shown}")
        else:
            lines.append("Result files: none found")
        excerpts = work.get("excerpts") or []
        if excerpts:
            lines.append("Short excerpts from result files:")
            for excerpt in excerpts:
                lines.append(f"[{excerpt['file']}]\n{excerpt['text']}")
        blocks.append("\n".join(lines))
    works_text = "\n\n".join(blocks) or "(no works found)"
    return f"""You are the Cereal Box manager. Write a brief, natural human-language summary of all the work collected under {root}/work-results.

{works_text}

Write the summary for the person who asked for the work. Rules:
- Use plain, warm, natural prose that a non-technical reader can follow.
- Start with one short sentence about the overall picture of all the works.
- Then give each work its own short paragraph, naming the work and saying in 1-3 sentences what was produced and what matters.
- Mention failed, incomplete, or empty works honestly; do not invent results or file contents.
- Do not use JSON, code blocks, tables, or Markdown headings. No bullet lists unless truly needed.
- Do not call tools and do not start new work.
- Keep the whole summary under about 350 words.
"""


def write_work_summary(root: Path, text: str) -> Path:
    """Save the manager's all-works summary under work-results/."""
    results_root = root / "work-results"
    results_root.mkdir(parents=True, exist_ok=True)
    path = results_root / WORK_SUMMARY_FILE
    path.write_text(text.strip() + "\n", encoding="utf-8")
    return path


def ask_manager(
    state: pipeline.WorkerState,
    prompt: str,
    label: str,
    timeout: float,
    *,
    thread: ManagerThread | None = None,
) -> str:
    if thread is not None and thread.session_id:
        actual = getattr(state, "session_id", "")
        if actual != thread.session_id:
            raise RuntimeError(
                "Manager thread changed during the run: "
                f"expected {thread.session_id!r}, got {actual!r}"
            )
    if thread is not None:
        state.log(f"[{pipeline.clock_text()}] MANAGER THREAD: {thread.session_id}")
    emit_event("manager_prompt", label=label, timeout=timeout)
    state.turn_end = None
    state.final_answer = ""
    state.pending_note = ""
    state.status = "pending"
    state.error = ""
    state.log(f"[{pipeline.clock_text()}] MANAGER PROMPT: {label}")
    pipeline.monitor_worker(state, prompt, timeout)
    if state.status != "completed":
        raise RuntimeError(f"manager {label} failed: {state.error or state.status}")
    if not state.final_answer.strip():
        raise RuntimeError(f"manager {label} returned no answer")
    answer = state.final_answer.strip()
    emit_event("manager_answer", label=label, text=answer)
    return answer


def start_manager(
    root: Path,
    request: str,
    serve_timeout: float,
    *,
    thread: ManagerThread | None = None,
    model: str = "",
) -> pipeline.WorkerState:
    manager_dir = root / MANAGER_FOLDER
    manager_dir.mkdir(parents=True, exist_ok=True)
    if thread is None:
        thread = ManagerThread.new_run(manager_dir)
    if thread.manager_dir.resolve() != manager_dir.resolve():
        raise RuntimeError(
            f"Manager thread belongs to {thread.manager_dir}, not {manager_dir}"
        )
    port = pipeline.find_free_port(3081)
    state = pipeline.WorkerState(
        name="Manager",
        directory=manager_dir,
        port=port,
        command=request,
    )
    state.log_path = manager_dir / MANAGER_LOG
    resume_session_id = thread.session_id or None
    try:
        pipeline.start_worker(
            state,
            manager_dir,
            serve_timeout,
            resume_session_id=resume_session_id,
            model=model,
        )
        thread.bind(state.session_id)
    except Exception:
        pipeline.kill_port_listeners(port)
        pipeline.close_terminal(state.terminal_process)
        raise
    if resume_session_id is not None:
        state.log(
            f"[{pipeline.clock_text()}] MANAGER SESSION REATTACHED: "
            f"reusing DSH session {state.session_id}"
        )
    else:
        state.log(
            f"[{pipeline.clock_text()}] MANAGER THREAD CREATED: "
            f"first and only DSH session for this run: {state.session_id}"
        )
    state.log(f"[{pipeline.clock_text()}] MANAGER THREAD STATE: {thread.state_path}")
    state.log(f"[{pipeline.clock_text()}] MANAGER SESSION READY")
    return state


def open_manager_window(
    state: pipeline.WorkerState,
) -> tuple[subprocess.Popen[bytes] | None, Path | None]:
    """Open one DSH window pinned to the Manager's exact Session.

    A failure to pin the window is reported and the run continues headless;
    the Manager thread itself is unaffected.
    """
    try:
        process, profile = pipeline.launch_chrome_tabs(
            [(state, state.token_url)],
            require_preselection=True,
        )
    except Exception as exc:
        state.log(f"[{pipeline.clock_text()}] MANAGER WINDOW UNAVAILABLE: {exc}")
        print(f"[Manager] could not open the Manager window: {exc}", flush=True)
        return None, None
    state.log(
        f"[{pipeline.clock_text()}] MANAGER WINDOW: pinned to DSH session {state.session_id}"
    )
    print(f"[Manager] window pinned to session {state.session_id}", flush=True)
    return process, profile


def summarize_works(
    root: Path,
    thread: ManagerThread,
    *,
    manager_timeout: float,
    serve_timeout: float,
) -> int:
    """Ask the manager to summarize every work under work-results in plain prose."""
    works = collect_works(root)
    work_names = [work["name"] for work in works]
    emit_event("summary_started", root=str(root), works=work_names)
    if not works:
        text = (
            "There are no completed works to summarize yet. "
            "Run a request first, then press Summarize work again."
        )
        print(f"\n{text}", flush=True)
        emit_event("works_summary", text=text, summary_path="", works=[])
        emit_event("done", exit_code=0, summary_path="", works=[])
        return 0

    manager_state: pipeline.WorkerState | None = None
    try:
        prompt = summarize_prompt(root, works)
        print(
            f"\nStarting the Cereal Box manager to summarize {len(works)} work(s)...",
            flush=True,
        )
        manager_state = start_manager(
            root, "Summarize all works in work-results", serve_timeout, thread=thread
        )
        emit_event(
            "manager_ready",
            port=manager_state.port,
            session_id=getattr(manager_state, "session_id", ""),
            log_path=str(manager_state.log_path),
            thread_state=str(thread.state_path),
        )
        answer = ask_manager(
            manager_state,
            prompt,
            WORK_SUMMARY_LABEL,
            manager_timeout,
            thread=thread,
        )
        summary_path = write_work_summary(root, answer)
        manager_state.log(
            f"[{pipeline.clock_text()}] WORK SUMMARY DELIVERED: {summary_path}"
        )
        generated_at = time.strftime("%Y-%m-%d %H:%M:%S")
        emit_event(
            "works_summary",
            text=answer,
            summary_path=str(summary_path),
            works=work_names,
            generated_at=generated_at,
        )
        print("\n===== Work summary =====\n", flush=True)
        print(answer)
        print(f"\nSaved: {summary_path}", flush=True)
        emit_event(
            "done",
            exit_code=0,
            summary_path=str(summary_path),
            works=work_names,
        )
        return 0
    except Exception as exc:
        if manager_state is not None:
            manager_state.log(f"[{pipeline.clock_text()}] WORK SUMMARY ERROR: {exc}")
        print(f"\nCould not summarize the works: {exc}", file=sys.stderr, flush=True)
        emit_event("error", message=str(exc))
        emit_event("done", exit_code=1, error=str(exc))
        return 1
    finally:
        if manager_state is not None:
            manager_state.log(f"[{pipeline.clock_text()}] CLOSING MANAGER SESSION")
            pipeline.kill_port_listeners(manager_state.port)
            pipeline.close_terminal(manager_state.terminal_process)
            manager_state.log(f"[{pipeline.clock_text()}] MANAGER SESSION CLOSED")


class ProgressSnapshot:
    """Thread-safe view of live worker state, updated from pipeline events."""

    def __init__(
        self,
        *,
        work_name: str = "",
        plan_summary: str = "",
        results_dir: str = "",
    ) -> None:
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._data: dict[str, Any] = {
            "work_name": work_name,
            "plan_summary": plan_summary,
            "results_dir": results_dir,
            "workers": {},
        }

    @property
    def lock(self) -> threading.Lock:
        return self._lock

    def has_workers(self) -> bool:
        with self._lock:
            return bool(self._data["workers"])

    def apply_event(self, event: dict[str, Any]) -> bool:
        """Apply one pipeline event; return True for a terminal worker milestone."""
        kind = event.get("event")
        worker = event.get("worker")
        milestone = False
        if str(kind or "").startswith("worker_") and worker == "Manager":
            return False
        with self._lock:
            workers: dict[str, Any] = self._data["workers"]
            if kind == "worker_starting" and worker:
                workers.setdefault(worker, self._blank_worker(worker))
                workers[worker].update(
                    status="starting",
                    command=event.get("command", ""),
                    port=event.get("port"),
                    directory=event.get("directory", ""),
                )
            elif kind == "worker_ready" and worker:
                info = workers.setdefault(worker, self._blank_worker(worker))
                info.update(status="running", session_id=event.get("session_id", ""), port=event.get("port"))
            elif kind == "worker_action" and worker:
                info = workers.setdefault(worker, self._blank_worker(worker))
                action = str(event.get("action", ""))
                info["actions"].append(action)
                info["action_count"] = int(info.get("action_count", 0)) + 1
            elif kind == "worker_pending" and worker:
                info = workers.setdefault(worker, self._blank_worker(worker))
                info["last_action"] = str(event.get("note", info.get("last_action", "")))
            elif kind == "worker_usage" and worker:
                info = workers.setdefault(worker, self._blank_worker(worker))
                info["token_total"] = int(event.get("tokens", info.get("token_total", 0)) or 0)
                info["cache_read_total"] = int(
                    event.get("cache_read", info.get("cache_read_total", 0)) or 0
                )
            elif kind == "worker_status" and worker:
                info = workers.setdefault(worker, self._blank_worker(worker))
                info["status"] = str(event.get("status", info.get("status", "")))
                info["error"] = str(event.get("error", ""))
                milestone = info["status"] in {"completed", "failed", "timeout", "stopped"}
            elif kind == "worker_collected" and worker:
                info = workers.setdefault(worker, self._blank_worker(worker))
                info["collected"] = list(event.get("files", []))
            elif kind in {"pipeline_started", "pipeline_finished"}:
                if event.get("work_name"):
                    self._data["work_name"] = event["work_name"]
                if event.get("results_dir"):
                    self._data["results_dir"] = event["results_dir"]
        return milestone

    @staticmethod
    def _blank_worker(name: str) -> dict[str, Any]:
        return {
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

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            workers = {}
            for name, info in self._data["workers"].items():
                copy = dict(info)
                copy["actions"] = list(info.get("actions", []))
                copy["collected"] = list(info.get("collected", []))
                if copy["actions"]:
                    copy["last_action"] = copy["actions"][-1]
                workers[name] = copy
            return {
                "work_name": self._data["work_name"],
                "plan_summary": self._data["plan_summary"],
                "results_dir": self._data["results_dir"],
                "elapsed_seconds": time.monotonic() - self._started,
                "workers": workers,
            }


class ManagerProgressReporter(threading.Thread):
    """Ask the Manager for periodic live updates while workers are running."""

    def __init__(
        self,
        manager_state: pipeline.WorkerState,
        thread: ManagerThread,
        interval: float,
        snapshot: ProgressSnapshot,
        timeout: float,
    ) -> None:
        super().__init__(name="manager-progress", daemon=True)
        self.manager_state = manager_state
        self.thread = thread
        self.interval = interval
        self.snapshot = snapshot
        self.timeout = timeout
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._count = 0
        self._last_signature: tuple[Any, ...] | None = None

    def wake(self) -> None:
        self._wake_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def _signature(self, snap: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(
            (name, info.get("status"), info.get("action_count", 0), info.get("error", ""))
            for name, info in sorted(snap.get("workers", {}).items())
        )

    def run(self) -> None:
        deadline = time.monotonic() + 8.0
        while not self._stop_event.is_set() and not self.snapshot.has_workers():
            if time.monotonic() >= deadline:
                break
            if self._stop_event.wait(0.25):
                return
        if self._stop_event.is_set():
            return
        self._report(initial=True)
        while not self._stop_event.is_set():
            self._wake_event.wait(self.interval)
            self._wake_event.clear()
            if self._stop_event.is_set():
                break
            self._report(initial=False)

    def _report(self, *, initial: bool) -> None:
        snap = self.snapshot.snapshot()
        signature = self._signature(snap)
        if not initial and signature == self._last_signature:
            return
        if self._count >= MAX_LIVE_PROGRESS_UPDATES:
            return
        self._last_signature = signature
        self._count += 1
        label = f"PROGRESS-{self._count}"
        try:
            answer = ask_manager(
                self.manager_state,
                progress_prompt(snap),
                label,
                self.timeout,
                thread=self.thread,
            )
        except Exception as exc:
            emit_event("manager_progress_error", label=label, error=str(exc))
            print(f"[Manager] live update {self._count} failed: {exc}", flush=True)
            return
        print(f"\n[Manager live update {self._count}] {answer}\n", flush=True)


def pipeline_supports_model(script: Path) -> bool:
    """Return whether *script* accepts the ``--model`` selector argument."""
    try:
        return "--model" in script.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False


def run_pipeline(
    root: Path,
    work_name: str,
    commands: list[str],
    timeout: float,
    serve_timeout: float,
    no_browser: bool,
    *,
    max_parallel: int = 3,
    max_actions: int = pipeline.DEFAULT_MAX_ACTIONS,
    max_read_image: int = pipeline.DEFAULT_MAX_READ_IMAGE,
    max_web_search: int = pipeline.DEFAULT_MAX_WEB_SEARCH,
    max_web_fetch: int = pipeline.DEFAULT_MAX_WEB_FETCH,
    max_heavy_artifacts: int = pipeline.DEFAULT_MAX_HEAVY_ARTIFACTS,
    max_tokens: int = pipeline.DEFAULT_MAX_TOKENS,
    total_budget_mode: str = "cost",
    total_budget: float = pipeline.DEFAULT_TOTAL_BUDGET,
    budget_currency: str = pipeline.DEFAULT_BUDGET_CURRENCY,
    cny_rate: float = pipeline.DEFAULT_CNY_RATE,
    events: bool = False,
    on_event: Any = None,
    model: str = "",
) -> tuple[int, str]:
    script = root / "pipeline.py"
    if not getattr(sys, "frozen", False) and not script.is_file():
        raise RuntimeError(f"pipeline.py not found in {root}")
    if getattr(sys, "frozen", False):
        command = [sys.executable, "--internal-pipeline"]
    else:
        command = [sys.executable, str(script)]
    command += [
        "--root",
        str(root),
        "--timeout",
        str(timeout),
        "--serve-timeout",
        str(serve_timeout),
        "--max-parallel",
        str(max_parallel),
        "--max-actions",
        str(max_actions),
        "--max-read-image",
        str(max_read_image),
        "--max-web-search",
        str(max_web_search),
        "--max-web-fetch",
        str(max_web_fetch),
        "--max-heavy-artifacts",
        str(max_heavy_artifacts),
        "--max-tokens",
        str(max_tokens),
        "--total-budget-mode",
        str(total_budget_mode),
        "--total-budget",
        str(total_budget),
        "--budget-currency",
        str(budget_currency),
        "--cny-rate",
        str(cny_rate),
    ]
    if no_browser:
        command.append("--no-browser")
    if events:
        command.append("--events")
    if model and pipeline_supports_model(script):
        command.extend(["--model", model])
    elif model:
        print(
            f"[Cereal Box] {script} does not accept --model; workers will use its default model.",
            flush=True,
        )
    input_text = "\n".join([work_name, str(len(commands)), *commands]) + "\n"
    process = subprocess.Popen(
        command,
        cwd=root,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(input_text)
    process.stdin.close()
    line_queue: "queue.Queue[str | None]" = queue.Queue()

    def reader() -> None:
        try:
            for line in process.stdout:
                line_queue.put(line)
        finally:
            line_queue.put(None)

    threading.Thread(target=reader, name="pipeline-reader", daemon=True).start()
    lines: list[str] = []
    while True:
        line = line_queue.get()
        if line is None:
            break
        sys.stdout.write(line)
        sys.stdout.flush()
        lines.append(line)
        if on_event is not None:
            parsed = parse_event_line(line)
            if parsed is not None:
                try:
                    on_event(parsed)
                except Exception:
                    pass
    return process.wait(), "".join(lines)


def result_files(results_dir: Path) -> list[str]:
    if not results_dir.is_dir():
        return []
    files: list[str] = []
    for path in sorted(results_dir.rglob("*")):
        if path.is_file() and path.name != "summary.json":
            files.append(f"{path.relative_to(results_dir).as_posix()} ({path.stat().st_size} bytes)")
    return files


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.home() / "cereal-box",
        help="cereal-box folder containing pipeline.py and Manager (default: ~/cereal-box)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=pipeline.MAX_WORKER_TIMEOUT,
        help="worker timeout passed to pipeline.py (hard cap: 600s)",
    )
    parser.add_argument("--serve-timeout", type=float, default=90, help="DSH startup timeout")
    parser.add_argument("--manager-timeout", type=float, default=300, help="manager response timeout")
    parser.add_argument(
        "--max-parallel",
        type=int,
        default=3,
        help="maximum workers running at once (1 = serial; 0 = all; default: 3)",
    )
    parser.add_argument(
        "--max-actions",
        type=int,
        default=pipeline.DEFAULT_MAX_ACTIONS,
        help="maximum tool calls per worker",
    )
    parser.add_argument(
        "--max-read-image",
        type=int,
        default=pipeline.DEFAULT_MAX_READ_IMAGE,
        help="maximum read_image calls per worker",
    )
    parser.add_argument(
        "--max-web-search",
        type=int,
        default=pipeline.DEFAULT_MAX_WEB_SEARCH,
        help="maximum web_search calls per worker",
    )
    parser.add_argument(
        "--max-web-fetch",
        type=int,
        default=pipeline.DEFAULT_MAX_WEB_FETCH,
        help="maximum web_fetch calls per worker",
    )
    parser.add_argument(
        "--max-heavy-artifacts",
        type=int,
        default=pipeline.DEFAULT_MAX_HEAVY_ARTIFACTS,
        help="maximum chart/spreadsheet build calls per worker",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=pipeline.DEFAULT_MAX_TOKENS,
        help="maximum total tokens per worker",
    )
    parser.add_argument(
        "--total-budget-mode",
        choices=("cost", "tokens"),
        default="cost",
        help="limit the whole run by cost or tokens",
    )
    parser.add_argument(
        "--total-budget",
        type=float,
        default=pipeline.DEFAULT_TOTAL_BUDGET,
        help="total run budget (currency amount or absolute token count)",
    )
    parser.add_argument(
        "--budget-currency",
        choices=("USD", "CNY"),
        default=pipeline.DEFAULT_BUDGET_CURRENCY,
        help="currency for a cost-mode total budget",
    )
    parser.add_argument(
        "--cny-rate",
        type=float,
        default=pipeline.DEFAULT_CNY_RATE,
        help="USD to CNY conversion rate",
    )
    parser.add_argument("--no-browser", action="store_true", help="pass --no-browser to pipeline.py")
    parser.add_argument(
        "--reuse-manager-thread",
        action="store_true",
        help=(
            "resume the Manager DSH thread recorded by the previous run instead of starting "
            "a new one; a missing recorded session fails instead of silently creating a new thread"
        ),
    )
    parser.add_argument(
        "--request-file",
        type=Path,
        default=None,
        help="read the user request from this file instead of interactive stdin",
    )
    parser.add_argument(
        "--events",
        action="store_true",
        help="emit structured JSON event lines for the station GUI",
    )
    parser.add_argument(
        "--progress-interval",
        type=float,
        default=0.0,
        help="seconds between Manager live progress updates while workers run (0 disables; default 0)",
    )
    parser.add_argument(
        "--confirm-mode",
        action="store_true",
        help="ask the Manager to reflect the command back and wait for user confirmation before planning",
    )
    parser.add_argument(
        "--model",
        default=deepseek_models.DEFAULT_CHOICE,
        choices=("", *deepseek_models.MODEL_IDS),
        help=(
            "DeepSeek model for the Manager and every worker Session "
            "(default: leave the DSH profile default in place)"
        ),
    )
    parser.add_argument(
        "--summarize-works",
        action="store_true",
        help=(
            "ask the manager to summarize every work under work-results in brief plain "
            "language, save work-results/work-summary.md, and exit; no workers are started"
        ),
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    set_event_mode(args.events)
    args.timeout = min(float(args.timeout), pipeline.MAX_WORKER_TIMEOUT)

    root = args.root.expanduser().resolve()
    if not root.is_dir():
        raise SystemExit(f"cereal-box folder does not exist: {root}")
    if not getattr(sys, "frozen", False) and not (root / "pipeline.py").is_file():
        raise SystemExit(f"pipeline.py not found in {root}")

    manager_dir = root / MANAGER_FOLDER
    manager_dir.mkdir(parents=True, exist_ok=True)
    thread = ManagerThread.new_run(manager_dir)
    reused_thread = False
    if args.reuse_manager_thread:
        try:
            thread = ManagerThread.load(manager_dir)
            reused_thread = True
            print(
                f"Reusing Manager thread {thread.session_id} from {thread.state_path}",
                flush=True,
            )
        except ManagerThreadError as exc:
            print(f"No reusable Manager thread ({exc}); starting a new thread.", flush=True)
            thread = ManagerThread.new_run(manager_dir)

    if args.summarize_works:
        summary_thread = thread
        if not args.reuse_manager_thread:
            try:
                summary_thread = ManagerThread.load(manager_dir)
                print(
                    f"Reusing Manager thread {summary_thread.session_id} from "
                    f"{summary_thread.state_path}",
                    flush=True,
                )
            except ManagerThreadError as exc:
                print(
                    f"No reusable Manager thread ({exc}); starting a new thread.",
                    flush=True,
                )
                summary_thread = ManagerThread.new_run(manager_dir)
        return summarize_works(
            root,
            summary_thread,
            manager_timeout=args.manager_timeout,
            serve_timeout=args.serve_timeout,
        )

    emit_event(
        "run_started",
        root=str(root),
        reuse_manager_thread=bool(args.reuse_manager_thread),
        reused_thread=reused_thread,
        progress_interval=args.progress_interval,
        events=bool(args.events),
        model=args.model,
    )

    if args.request_file is not None:
        request = read_request_file(args.request_file)
    else:
        request = ask_request()
    manager_state: pipeline.WorkerState | None = None
    manager_browser: subprocess.Popen[bytes] | None = None
    manager_browser_profile: Path | None = None
    reporter: ManagerProgressReporter | None = None
    try:
        print("\nStarting the Cereal Box manager...", flush=True)
        manager_state = start_manager(
            root, request, args.serve_timeout, thread=thread, model=args.model
        )
        manager_state.log(f"[{pipeline.clock_text()}] USER REQUEST COLLECTED")
        emit_event(
            "manager_ready",
            port=manager_state.port,
            session_id=getattr(manager_state, "session_id", ""),
            log_path=str(manager_state.log_path),
            thread_state=str(thread.state_path),
        )

        def ensure_manager_window() -> None:
            nonlocal manager_browser, manager_browser_profile
            if args.no_browser or manager_state is None:
                return
            if manager_browser is not None and manager_browser.poll() is None:
                return
            if manager_browser is not None or manager_browser_profile is not None:
                pipeline.close_browser(manager_browser, manager_browser_profile)
                manager_browser = None
                manager_browser_profile = None
            manager_browser, manager_browser_profile = open_manager_window(manager_state)

        ensure_manager_window()

        if args.confirm_mode:
            manager_state.log(
                f"[{pipeline.clock_text()}] CONFIRMATION REQUESTED BEFORE PLANNING"
            )
            understanding = ask_manager(
                manager_state,
                confirmation_prompt(request),
                "COMMAND CONFIRMATION",
                args.manager_timeout,
                thread=thread,
            )
            manager_state.log(
                f"[{pipeline.clock_text()}] MANAGER UNDERSTANDING:\n{understanding}"
            )
            emit_event(
                "confirm_mode_request",
                text=understanding,
                request=request,
            )
            if args.events:
                try:
                    decision = sys.stdin.readline()
                except Exception:
                    decision = ""
            else:
                print("\nManager's understanding:\n", flush=True)
                print(understanding, flush=True)
                try:
                    decision = input("\nConfirm and run? [y]es / [r]efine: ")
                except EOFError:
                    decision = ""
            if confirmation_accepted(decision):
                manager_state.log(
                    f"[{pipeline.clock_text()}] USER CONFIRMED COMMAND UNDERSTANDING"
                )
                emit_event("confirm_mode_confirmed")
            else:
                manager_state.log(
                    f"[{pipeline.clock_text()}] USER CHOSE TO REFINE; NO WORKERS STARTED"
                )
                emit_event("confirm_mode_refined")
                emit_event("done", exit_code=0, aborted=True)
                print("\nRefine the command and run again; no workers were started.", flush=True)
                return 0

        plan: tuple[str, str, list[str], str] | None = None
        prompt = triage_prompt(request, root)
        for attempt in range(1, 4):
            answer = ask_manager(
                manager_state,
                prompt,
                f"TRIAGE-{attempt}",
                args.manager_timeout,
                thread=thread,
            )
            try:
                plan = parse_triage(answer)
                break
            except ValueError as exc:
                manager_state.log(f"[{pipeline.clock_text()}] TRIAGE PARSE ERROR: {exc}")
                print(f"Manager triage was not usable: {exc}", flush=True)
                emit_event("triage_rejected", attempt=attempt, error=str(exc))
                if attempt == 3:
                    raise RuntimeError(f"manager triage failed after 3 attempts: {exc}") from exc
                prompt = retry_prompt(str(exc))
        assert plan is not None
        raw_work_name, plan_summary, commands, agent_reason = plan
        work_name = unique_work_name(root, raw_work_name)
        manager_state.log(
            f"[{pipeline.clock_text()}] TRIAGE ACCEPTED\n"
            f"WORK NAME: {work_name}\n"
            f"AGENT COUNT: {len(commands)}\n"
            f"AGENT COUNT REASON: {agent_reason or '(not required)'}\n"
            f"PLAN: {plan_summary}\n"
            + "\n".join(f"JOB {index}: {command}" for index, command in enumerate(commands, start=1))
        )
        emit_event(
            "plan",
            work_name=work_name,
            summary=plan_summary,
            agent_count=len(commands),
            reason=agent_reason,
            jobs=[
                {"worker": f"worker-{index}", "command": command}
                for index, command in enumerate(commands, start=1)
            ],
        )
        if len(commands) > pipeline.MAX_AGENTS_BEFORE_WARNING:
            manager_state.log(
                f"[{pipeline.clock_text()}] WARNING: MANAGER REQUESTED {len(commands)} AGENTS "
                f"(more than {pipeline.MAX_AGENTS_BEFORE_WARNING})"
            )
            if args.events:
                confirmed = confirm_manager_agent_count_events(len(commands), agent_reason)
            else:
                confirmed = confirm_manager_agent_count(len(commands), agent_reason)
            if not confirmed:
                manager_state.log(
                    f"[{pipeline.clock_text()}] USER ABORTED {len(commands)}-AGENT PLAN; NO WORKERS STARTED"
                )
                print("\nAborted by user; no workers were started.", flush=True)
                emit_event("agents_aborted", count=len(commands))
                emit_event("done", exit_code=1, aborted=True)
                return 1
            emit_event("agents_confirmed", count=len(commands))
            manager_state.log(f"[{pipeline.clock_text()}] USER CONFIRMED {len(commands)}-AGENT PLAN")
        print(f"\nManager plan: work name={work_name}, agents={len(commands)}", flush=True)
        if plan_summary:
            print(f"Summary: {plan_summary}", flush=True)
        for index, command in enumerate(commands, start=1):
            print(f"  worker-{index}: {command}", flush=True)

        manager_state.log(f"[{pipeline.clock_text()}] STARTING PIPELINE")
        results_dir = root / "work-results" / work_name
        emit_event(
            "pipeline_launching",
            work_name=work_name,
            results_dir=str(results_dir),
            agent_count=len(commands),
        )
        snapshot = ProgressSnapshot(
            work_name=work_name,
            plan_summary=plan_summary,
            results_dir=str(results_dir),
        )
        if args.progress_interval and args.progress_interval > 0:
            reporter = ManagerProgressReporter(
                manager_state,
                thread,
                args.progress_interval,
                snapshot,
                min(args.manager_timeout, 90.0),
            )

        def on_pipeline_event(event: dict[str, Any]) -> None:
            milestone = snapshot.apply_event(event)
            if milestone and reporter is not None:
                reporter.wake()

        if reporter is not None:
            reporter.start()
        exit_code, output = run_pipeline(
            root,
            work_name,
            commands,
            args.timeout,
            args.serve_timeout,
            args.no_browser,
            max_parallel=args.max_parallel,
            max_actions=args.max_actions,
            max_read_image=args.max_read_image,
            max_web_search=args.max_web_search,
            max_web_fetch=args.max_web_fetch,
            max_heavy_artifacts=args.max_heavy_artifacts,
            max_tokens=args.max_tokens,
            total_budget_mode=args.total_budget_mode,
            total_budget=args.total_budget,
            budget_currency=args.budget_currency,
            cny_rate=args.cny_rate,
            events=args.events,
            on_event=on_pipeline_event,
            model=args.model,
        )
        if reporter is not None:
            reporter.stop()
            reporter.join(timeout=min(args.manager_timeout, 90.0) + 20.0)
            reporter = None
        manager_state.log(f"[{pipeline.clock_text()}] PIPELINE EXIT CODE: {exit_code}")
        emit_event("pipeline_exit", exit_code=exit_code, work_name=work_name, results_dir=str(results_dir))

        files = result_files(results_dir)
        summary_path = results_dir / "summary.json"
        summary_text = ""
        if summary_path.is_file():
            try:
                summary_text = summary_path.read_text(encoding="utf-8")
            except OSError:
                pass
        output_tail = "\n".join(output.splitlines()[-80:])
        manager_state.log(
            f"[{pipeline.clock_text()}] PIPELINE RESULT\n"
            f"RESULTS DIR: {results_dir}\n"
            f"FILES: {', '.join(files) if files else '(none)'}\n"
            f"OUTPUT TAIL:\n{output_tail}"
        )

        ensure_manager_window()
        briefing = ask_manager(
            manager_state,
            briefing_prompt(exit_code, work_name, results_dir, files, summary_text, output_tail),
            "FINAL BRIEFING",
            args.manager_timeout,
            thread=thread,
        )
        manager_state.log(f"[{pipeline.clock_text()}] MANAGER BRIEFING DELIVERED")
        emit_event(
            "briefing",
            text=briefing,
            work_name=work_name,
            results_dir=str(results_dir),
            result_files=files,
            exit_code=exit_code,
        )

        print("\n===== Manager briefing =====\n", flush=True)
        print(briefing)
        print(f"\nResults: {results_dir}")
        print(f"Manager log: {manager_state.log_path}")
        print(f"Manager thread: {getattr(manager_state, 'session_id', '')} ({thread.state_path})")
        emit_event(
            "done",
            exit_code=0 if exit_code == 0 else 1,
            work_name=work_name,
            results_dir=str(results_dir),
            result_files=files,
        )
        return 0 if exit_code == 0 else 1
    except Exception as exc:
        if manager_state is not None:
            manager_state.log(f"[{pipeline.clock_text()}] ERROR: {exc}")
        print(f"\ninit failed: {exc}", file=sys.stderr)
        emit_event("error", message=str(exc))
        emit_event("done", exit_code=1, error=str(exc))
        return 1
    finally:
        if reporter is not None:
            reporter.stop()
            reporter.join(timeout=5.0)
        if manager_browser is not None or manager_browser_profile is not None:
            pipeline.close_browser(manager_browser, manager_browser_profile)
            manager_browser = None
            manager_browser_profile = None
        if manager_state is not None:
            manager_state.log(f"[{pipeline.clock_text()}] CLOSING MANAGER SESSION")
            pipeline.kill_port_listeners(manager_state.port)
            pipeline.close_terminal(manager_state.terminal_process)
            manager_state.log(f"[{pipeline.clock_text()}] MANAGER SESSION CLOSED")


if __name__ == "__main__":
    raise SystemExit(main())
