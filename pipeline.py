#!/usr/bin/env python3
"""Run multiple commands in parallel through DeepSeek Harness web workers.

The pipeline:
  * asks for a work name (results land in work-results/<work-name>/)
  * asks how many agents to run (default 2; workers are worker-1, worker-2, ...)
  * asks for one command per agent (leave empty to skip that agent)
  * opens a terminal per worker, each running ``dh web`` on a different port
  * opens a browser tab for each DSH instance and selects that worker's session
  * submits the matching command to each session through the DSH API
  * records the tool actions and outcome in each worker's ``log.txt``
  * resets each worker folder before the harness opens, keeping only
    ``log.txt`` and ``web.log`` so no stale task files reach a new worker
  * copies newly created or modified worker files into work-results/<work-name>/
  * closes the terminals, DSH servers, and browser window once collection is done
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

try:
    import requests
except ImportError as exc:  # pragma: no cover - helpful runtime error
    raise SystemExit("This script needs the 'requests' Python package.") from exc

try:
    import websocket
except ImportError:  # pragma: no cover - Chrome selection is best-effort
    websocket = None

from cereal_events import emit_event, set_event_mode
import deepseek_models
import usage_metrics


def emit_worker_event(event: str, state: "WorkerState", **fields: Any) -> None:
    """Emit worker progress events; the Manager session is not a worker."""
    if getattr(state, "name", "") == "Manager":
        return
    emit_event(event, source="pipeline", worker=state.name, **fields)


DEFAULT_AGENT_COUNT = 2
MAX_AGENTS_BEFORE_WARNING = 5
MAX_AGENTS_HARD = 8
MAX_WORKER_TIMEOUT = 600.0
DEFAULT_MAX_ACTIONS = 60
DEFAULT_MAX_READ_IMAGE = 3
DEFAULT_MAX_WEB_SEARCH = 8
DEFAULT_MAX_WEB_FETCH = 6
DEFAULT_MAX_HEAVY_ARTIFACTS = 4
DEFAULT_MAX_TOKENS = 8_000_000
DEFAULT_TOTAL_BUDGET = 5.0
DEFAULT_BUDGET_CURRENCY = "USD"
DEFAULT_CNY_RATE = 7.2
DSH_NPX_SPEC = "@deepseek-ai/dsh@0.3.0-rc.2"
FULL_ACCESS_PRESET = "danger-full-access"
RUNNER_FILES = {"log.txt", "web.log"}
URL_RE = re.compile(r"http://(?:127\.0\.0\.1|localhost):\d+/\?token=[A-Za-z0-9_\-]+")
HEAVY_ARTIFACT_RE = re.compile(
    r"(openpyxl|xlsxwriter|matplotlib|pyplot|to_excel|ExcelWriter|build_workbook|"
    r"build_chart|\.xlsx\b|\.xls\b|\.ods\b|chart\.png\b|spreadsheet)",
    re.IGNORECASE,
)


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def clock_text() -> str:
    return datetime.now().strftime("%H:%M:%S")


def find_free_port(start: int) -> int:
    """Return the first loopback TCP port at or above *start* that can be bound."""
    for port in range(start, start + 200):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError(f"no free loopback port found starting at {start}")


def append_log(log_path: Path, text: str) -> None:
    """Append one or more lines to a worker log, creating it when needed."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if not text.endswith("\n"):
        text += "\n"
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()


def _compact(value: Any, limit: int = 360) -> str:
    if isinstance(value, str):
        rendered = value
    else:
        rendered = json.dumps(value, ensure_ascii=False, sort_keys=True)
    rendered = rendered.replace("\r", " ").replace("\n", "\\n")
    if len(rendered) > limit:
        return rendered[: limit - 3] + "..."
    return rendered


def summarize_tool_call(name: str, raw_arguments: str) -> str:
    """Turn a model tool call into one readable action line."""
    try:
        arguments = json.loads(raw_arguments) if raw_arguments else {}
    except (TypeError, json.JSONDecodeError):
        return f"{name}: {_compact(raw_arguments)}"

    if not isinstance(arguments, dict):
        return f"{name}: {_compact(arguments)}"

    if name in {"write", "edit", "read", "read_image"}:
        detail = arguments.get("file_path", arguments.get("path", ""))
    elif name == "bash":
        detail = arguments.get("command", "")
    elif name == "apply_patch":
        detail = arguments.get("patch", arguments.get("input", ""))
    elif name == "glob":
        detail = f"pattern={arguments.get('pattern', '')} path={arguments.get('path', '')}"
    elif name == "grep":
        detail = f"pattern={arguments.get('pattern', '')} path={arguments.get('path', '')}"
    elif name == "todo_write":
        detail = "updated the todo list"
    else:
        detail = arguments
    return f"{name}: {_compact(detail)}"


@dataclass
class WorkerLimits:
    """Per-worker token-burn guard rails enforced by ``monitor_worker``."""

    max_actions: int = DEFAULT_MAX_ACTIONS
    max_read_image: int = DEFAULT_MAX_READ_IMAGE
    max_web_search: int = DEFAULT_MAX_WEB_SEARCH
    max_web_fetch: int = DEFAULT_MAX_WEB_FETCH
    max_heavy_artifacts: int = DEFAULT_MAX_HEAVY_ARTIFACTS
    max_tokens: int = DEFAULT_MAX_TOKENS


@dataclass
class RunBudget:
    """Shared total budget across every worker in one pipeline run."""

    mode: str = "cost"
    limit: float = DEFAULT_TOTAL_BUDGET
    currency: str = DEFAULT_BUDGET_CURRENCY
    cny_rate: float = DEFAULT_CNY_RATE
    pricing: dict[str, Any] = field(default_factory=dict)
    stop_event: threading.Event = field(default_factory=threading.Event)
    token_total: int = 0
    cost_usd_total: float = 0.0
    exceeded_reason: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, tokens: int, cost_usd: float) -> bool:
        with self._lock:
            self.token_total += max(0, int(tokens))
            self.cost_usd_total += max(0.0, float(cost_usd))
            if self.limit <= 0:
                return False
            if self.mode == "tokens":
                if self.token_total > self.limit:
                    self.exceeded_reason = (
                        f"total tokens used {self.token_total:,}, "
                        f"limit {self.limit:,.0f}"
                    )
                    self.stop_event.set()
                    return True
            else:
                limit_usd = (
                    self.limit / max(0.01, self.cny_rate)
                    if self.currency.upper() == "CNY"
                    else self.limit
                )
                if self.cost_usd_total > limit_usd:
                    self.exceeded_reason = (
                        f"total cost used ${self.cost_usd_total:.4f}, "
                        f"limit {self.limit:.2f} {self.currency.upper()}"
                    )
                    self.stop_event.set()
                    return True
        return False

    def describe(self) -> str:
        if self.mode == "tokens":
            return f"{self.limit:,.0f} total tokens"
        return f"{self.limit:.2f} {self.currency.upper()} total cost"


def is_heavy_artifact_call(name: str, raw_arguments: str) -> bool:
    """Best-effort detection of chart/spreadsheet generation tool calls."""
    if name not in {"bash", "write", "apply_patch"}:
        return False
    try:
        arguments = json.loads(raw_arguments) if raw_arguments else {}
    except (TypeError, json.JSONDecodeError):
        arguments = raw_arguments
    if isinstance(arguments, dict):
        if name == "bash":
            text = str(arguments.get("command", ""))
        else:
            text = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
    else:
        text = str(arguments)
    if name in {"write", "apply_patch"}:
        # Only count files that are themselves spreadsheet/chart artifacts or
        # scripts that directly build one.  Plain source edits are not counted.
        return bool(
            re.search(
                r"(\.xlsx\b|\.xls\b|\.ods\b|chart\.png\b|openpyxl|xlsxwriter|"
                r"matplotlib|pyplot|build_workbook|build_chart)",
                text,
                re.IGNORECASE,
            )
        )
    return bool(HEAVY_ARTIFACT_RE.search(text))


def assistant_text(message: Any) -> str:
    """Extract visible text from an assistant message payload."""
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    chunks: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                chunks.append(text)
    return "".join(chunks)


class DSHAPIError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


class DSHClient:
    """Small authenticated client for the DSH web RPC endpoint."""

    def __init__(self, token_url: str):
        parsed = urlparse(token_url)
        if parsed.scheme not in {"http", "https"} or parsed.netloc == "":
            raise ValueError(f"invalid DSH URL: {token_url!r}")
        self.base = f"{parsed.scheme}://{parsed.netloc}"
        self.http = requests.Session()
        response = self.http.get(token_url, allow_redirects=True, timeout=30)
        response.raise_for_status()

    def rpc(self, namespace: str, method: str, arguments: dict[str, Any], timeout: float = 60) -> Any:
        rpc_id = str(uuid.uuid4())
        payload = {
            "type": "client-request",
            "rpcId": rpc_id,
            "method": f"{namespace}/{method}",
            "payload": {"args": arguments},
        }
        response = self.http.post(
            f"{self.base}/api/{namespace}/{method}",
            json=payload,
            timeout=timeout,
        )
        response.raise_for_status()
        envelope = response.json()
        result = envelope.get("result") if isinstance(envelope, dict) else None
        if not isinstance(result, dict):
            raise DSHAPIError("gateway/internal", "DSH returned a malformed RPC response")
        if result.get("ok") is not True:
            error = result.get("error")
            if isinstance(error, dict):
                raise DSHAPIError(
                    str(error.get("code", "gateway/internal")),
                    str(error.get("message", "DSH API request failed")),
                )
            raise DSHAPIError("gateway/internal", "DSH API request failed")
        return result.get("value")

    def create_session(self, cwd: Path, session_id: str | None = None) -> str:
        """Create a DSH Session, optionally naming it so DSH can reuse a blank one.

        DSH's ``session/create`` is a draft creator: a named *blank* Session is
        reused, but a Session that has already started a turn is left alone and
        a different Session is returned.  Callers that need to reattach to a
        started conversation must therefore check/reuse the recorded id instead
        of calling this method again (see :func:`open_worker_session` and
        ``manager_thread.ManagerThread``).
        """
        request: dict[str, Any] = {"cwd": str(cwd)}
        if session_id:
            request["sessionId"] = session_id
        value = self.rpc("session", "create", {"request": request})
        if not isinstance(value, dict) or not isinstance(value.get("sessionId"), str):
            raise DSHAPIError("gateway/internal", "session/create returned no sessionId")
        return value["sessionId"]

    def session_exists(self, session_id: str) -> bool:
        """Return whether *session_id* exists, without activating its Agent.

        ``session/state`` is the passive read; it resolves a cold Session from
        persistence but does not create or resume an Agent.  Only the explicit
        ``session/not-found`` answer means absence; transport/internal errors
        propagate so a flaky server is never mistaken for a missing thread.
        """
        try:
            self.state(session_id)
            return True
        except DSHAPIError as exc:
            if exc.code == "session/not-found":
                return False
            raise

    def set_permission(self, session_id: str, preset: str = FULL_ACCESS_PRESET) -> None:
        value = self.rpc(
            "permissionPresets",
            "set",
            {"request": {"sessionId": session_id, "preset": preset}},
        )
        if not isinstance(value, dict) or value.get("currentValue") != preset:
            raise DSHAPIError("gateway/internal", f"could not set permission preset {preset!r}")

    def select_model(
        self,
        session_id: str,
        model: str,
        provider: str = deepseek_models.PROVIDER,
    ) -> dict[str, Any]:
        """Apply *model* to one Session through DSH's ``session/selectModel``.

        DSH records the selection on the Session and also saves it as the
        profile default in the background; the selected model owns subsequent
        requests.  Raises :class:`DSHAPIError` when the provider does not offer
        the model or the selection is not confirmed.
        """
        if not model:
            raise ValueError("select_model needs a non-empty model id")
        value = self.rpc(
            "session",
            "selectModel",
            {
                "request": {
                    "sessionId": session_id,
                    "provider": provider,
                    "model": model,
                }
            },
        )
        selected = value.get("selected") if isinstance(value, dict) else None
        if (
            not isinstance(selected, dict)
            or selected.get("provider") != provider
            or selected.get("model") != model
        ):
            raise DSHAPIError(
                "gateway/internal",
                f"session/selectModel did not confirm {provider}/{model} for session {session_id}",
            )
        return selected

    def prompt(self, session_id: str, text: str) -> None:
        value = self.rpc(
            "session",
            "prompt",
            {
                "request": {
                    "sessionId": session_id,
                    "requestId": str(uuid.uuid4()),
                    "mode": "queue",
                    "content": [{"type": "text", "text": text}],
                }
            },
        )
        if not isinstance(value, dict) or value.get("accepted") is not True:
            raise DSHAPIError("gateway/internal", "session/prompt was not accepted")

    def cancel(self, session_id: str) -> None:
        """Cancel the active turn without discarding the session's queue."""
        value = self.rpc(
            "session",
            "cancel",
            {"request": {"sessionId": session_id}},
        )
        if not isinstance(value, dict) or value.get("accepted") is not True:
            raise DSHAPIError("gateway/internal", "session/cancel was not accepted")

    def events(self, session_id: str) -> list[dict[str, Any]]:
        value = self.rpc(
            "session",
            "events",
            {
                "request": {
                    "address": {"kind": "session", "sessionId": session_id},
                    "maxMessages": 500,
                }
            },
        )
        records = value.get("records", []) if isinstance(value, dict) else []
        return [record["event"] for record in records if isinstance(record, dict) and isinstance(record.get("event"), dict)]

    def state(self, session_id: str) -> dict[str, Any]:
        value = self.rpc("session", "state", {"request": {"sessionId": session_id}})
        return value if isinstance(value, dict) else {}


def terminal_command(worker_dir: Path, port: int) -> str:
    """Shell script run inside the visible terminal window."""
    return "\n".join(
        [
            f"cd {shlex.quote(str(worker_dir))} || exit 1",
            f"export DSH_PERMISSION_MODE={shlex.quote(FULL_ACCESS_PRESET)}",
            f"run_dsh() {{ npx {shlex.quote(DSH_NPX_SPEC)} \"$@\"; }}",
            "if type dh >/dev/null 2>&1; then",
            f"  dh web --port {port} --no-open 2>&1 | tee web.log",
            "  rc=${PIPESTATUS[0]}",
            "else",
            f"  run_dsh web --port {port} --no-open 2>&1 | tee web.log",
            "  rc=${PIPESTATUS[0]}",
            "fi",
            'echo',
            'echo "DSH web exited with status ${rc}. This terminal stays open for inspection."',
            "exec bash -i",
        ]
    )


def launch_terminal(title: str, command: str) -> subprocess.Popen[bytes]:
    """Open a new terminal window and run *command* in it."""
    candidates: list[tuple[str, list[str]]] = []
    for name in ("gnome-terminal", "x-terminal-emulator", "konsole", "xfce4-terminal", "xterm"):
        executable = shutil.which(name)
        if executable is None:
            continue
        if name == "gnome-terminal":
            candidates.append((executable, [executable, f"--title={title}", "--window", "--", "bash", "-ic", command]))
        elif name == "konsole":
            candidates.append((executable, [executable, "--new-tab", "-e", "bash", "-ic", command]))
        elif name == "xfce4-terminal":
            candidates.append((executable, [executable, "-T", title, "-x", "bash", "-ic", command]))
        else:
            candidates.append((executable, [executable, "-T", title, "-e", "bash", "-ic", command]))

    errors: list[str] = []
    for executable, args in candidates:
        try:
            return subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            errors.append(f"{executable}: {exc}")
    if errors:
        raise RuntimeError("could not open a terminal window: " + "; ".join(errors))
    raise RuntimeError("no terminal emulator found (tried gnome-terminal, x-terminal-emulator, konsole, xfce4-terminal, xterm)")


def _pids_on_port(port: int) -> list[int]:
    """Return PIDs of processes listening on *port* (TCP). Best-effort."""
    pids: set[int] = set()
    lsof = shutil.which("lsof")
    if lsof:
        try:
            out = subprocess.run(
                [lsof, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                capture_output=True, text=True, timeout=5,
            )
            for line in out.stdout.splitlines():
                line = line.strip()
                if line.isdigit():
                    pids.add(int(line))
        except (OSError, subprocess.SubprocessError):
            pass
    if not pids:
        fuser = shutil.which("fuser")
        if fuser:
            try:
                out = subprocess.run(
                    [fuser, f"{port}/tcp"],
                    capture_output=True, text=True, timeout=5,
                )
                for token in out.stdout.split() + out.stderr.split():
                    token = token.strip()
                    if token.isdigit():
                        pids.add(int(token))
            except (OSError, subprocess.SubprocessError):
                pass
    return sorted(pids)


def kill_port_listeners(port: int, grace: float = 2.0) -> None:
    """Terminate any process listening on *port*. Best-effort; never raises."""
    pids = _pids_on_port(port)
    if not pids:
        return
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not any(pid in _pids_on_port(port) for pid in pids):
            return
        time.sleep(0.1)
    for pid in _pids_on_port(port):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def close_terminal(process: subprocess.Popen[bytes] | None, grace: float = 3.0) -> None:
    """Close a terminal window opened by :func:`launch_terminal`."""
    if process is None or process.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            process.terminate()
        except OSError:
            return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return
        time.sleep(0.1)
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            process.kill()
        except OSError:
            pass


def close_browser(process: subprocess.Popen[bytes] | None, profile_dir: Path | None, grace: float = 5.0) -> None:
    """Terminate the dedicated Chrome instance and remove its temp profile."""
    if process is not None and process.poll() is None:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.terminate()
            except OSError:
                pass
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if process.poll() is not None:
                break
            time.sleep(0.1)
        if process.poll() is None:
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    process.kill()
                except OSError:
                    pass
    if profile_dir is not None:
        try:
            shutil.rmtree(profile_dir, ignore_errors=True)
        except OSError:
            pass


def wait_for_dsh_url(web_log: Path, timeout: float = 90) -> str:
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        try:
            text = web_log.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            text = ""
            last_error = str(exc)
        match = URL_RE.search(text)
        if match:
            return match.group(0)
        time.sleep(0.25)
    detail = ""
    if web_log.exists():
        try:
            tail = web_log.read_text(encoding="utf-8", errors="replace").splitlines()[-12:]
            detail = "\n" + "\n".join(tail)
        except OSError:
            pass
    raise RuntimeError(f"timed out waiting for dh web URL in {web_log} ({last_error}){detail}")


def snapshot_files(directory: Path) -> dict[str, tuple[int, int]]:
    """Snapshot worker files, excluding runner-owned files."""
    result: dict[str, tuple[int, int]] = {}
    for path in directory.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(directory).as_posix()
        if relative in RUNNER_FILES:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        result[relative] = (stat.st_mtime_ns, stat.st_size)
    return result


def clean_worker_directory(directory: Path) -> list[str]:
    """Remove task artifacts from a worker folder, keeping runner-owned logs.

    Worker folders exist only to host the DSH page (``web.log``) and to track
    the worker itself (``log.txt``). Task output belongs in
    ``work-results/<work-name>/``. Removing everything else before a new
    harness starts prevents files from an earlier task from being visible to
    the next agent.
    """
    if not directory.name.startswith("worker-"):
        raise RuntimeError(f"refusing to clean non-worker directory: {directory}")
    if not directory.is_dir():
        return []
    if directory.resolve() == directory.resolve().parent:
        raise RuntimeError(f"refusing to clean filesystem root: {directory}")
    removed: list[str] = []
    for entry in sorted(directory.iterdir(), key=lambda item: item.name):
        if entry.name in RUNNER_FILES:
            continue
        try:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
        except FileNotFoundError:
            continue
        removed.append(entry.name)
    return removed


def build_prompt(
    command: str,
    worker_dir: Path,
    results_dir: Path,
    limits: WorkerLimits | None = None,
) -> str:
    limits = limits or WorkerLimits()
    token_limit = (
        f", and {limits.max_tokens / 1_000_000:.1f}M total tokens"
        if limits.max_tokens > 0
        else ""
    )
    return (
        f"{command}\n\n"
        "Runner instructions:\n"
        f"- Work in your current directory: {worker_dir}\n"
        f"- Put every file you create or modify for this task in the current directory (or a subdirectory of it). "
        f"The runner will copy new or modified files into {results_dir}.\n"
        "- Do not modify log.txt or web.log; the runner owns those files.\n"
        "- The worker folder is reset before each run; only log.txt and web.log are kept from earlier tasks.\n"
        "- Complete the task fully before ending your turn.\n"
        "- Budget (enforced by the runner; crossing a limit cancels your turn): "
        f"at most {limits.max_actions} tool calls, {limits.max_read_image} image reads, "
        f"{limits.max_web_search} web searches, {limits.max_web_fetch} web fetches, "
        f"{limits.max_heavy_artifacts} chart/spreadsheet build runs{token_limit}.\n"
        "- Do not create charts or spreadsheets unless the task explicitly requires them; "
        "if required, generate the final artifact in one pass and avoid repeated rebuilds.\n"
        "- Keep outputs short. Do not re-read whole files or take repeated screenshots; "
        "write findings to files and finish with a short report.\n"
    )


@dataclass
class WorkerState:
    name: str
    directory: Path
    port: int
    token_url: str = ""
    client: DSHClient | None = None
    session_id: str = ""
    command: str = ""
    model: str = ""
    clean_worker_dir: bool = False
    log_path: Path = field(init=False)
    web_log: Path = field(init=False)
    terminal_process: subprocess.Popen[bytes] | None = None
    before: dict[str, tuple[int, int]] = field(default_factory=dict)
    seen_seqs: set[int] = field(default_factory=set)
    final_answer: str = ""
    turn_end: dict[str, Any] | None = None
    status: str = "pending"
    error: str = ""
    collected: list[str] = field(default_factory=list)
    pending_note: str = ""
    action_count: int = 0
    tool_counts: dict[str, int] = field(default_factory=dict)
    token_total: int = 0
    cache_read_total: int = 0
    heavy_artifact_count: int = 0

    def __post_init__(self) -> None:
        self.log_path = self.directory / "log.txt"
        self.web_log = self.directory / "web.log"

    def log(self, text: str) -> None:
        append_log(self.log_path, text)

    def log_action(self, text: str) -> None:
        self.log(f"[{clock_text()}] ACTION: {text}")


def open_worker_session(
    client: DSHClient,
    directory: Path,
    resume_session_id: str | None = None,
) -> str:
    """Return the Session a worker should use, creating one only for a new run.

    ``resume_session_id`` is used for an explicit reattach (the Manager thread
    within one run, or an opted-in resumed run).  A recorded Session is never
    passed back through ``create`` because DSH would fork a started thread.
    """
    if resume_session_id is None:
        return client.create_session(directory)
    if not client.session_exists(resume_session_id):
        raise RuntimeError(
            f"recorded DSH session {resume_session_id!r} no longer exists; "
            "refusing to create a new thread"
        )
    return resume_session_id


def start_worker(
    state: WorkerState,
    results_dir: Path,
    serve_timeout: float,
    *,
    resume_session_id: str | None = None,
    model: str = "",
) -> None:
    state.directory.mkdir(parents=True, exist_ok=True)
    emit_worker_event(
        "worker_starting",
        state,
        port=state.port,
        command=state.command,
        directory=str(state.directory),
    )
    removed_stale: list[str] = []
    if state.clean_worker_dir:
        removed_stale = clean_worker_directory(state.directory)
    try:
        state.web_log.unlink()
    except FileNotFoundError:
        pass
    state.log(
        "\n"
        "================================================================\n"
        f"RUN START: {now_text()}  ({state.name})\n"
        f"COMMAND: {state.command}\n"
        f"WORKER DIR: {state.directory}\n"
        f"RESULTS DIR: {results_dir}\n"
        f"DSH PORT: {state.port}\n"
        "================================================================\n"
    )
    if removed_stale:
        state.log(
            f"[{clock_text()}] CLEAN: removed stale worker files: {', '.join(removed_stale)}"
        )
    print(f"[{state.name}] opening terminal and starting dh web on port {state.port}...", flush=True)
    state.terminal_process = launch_terminal(
        f"DSH {state.name} :{state.port}",
        terminal_command(state.directory, state.port),
    )
    state.token_url = wait_for_dsh_url(state.web_log, timeout=serve_timeout)
    state.client = DSHClient(state.token_url)
    state.session_id = open_worker_session(state.client, state.directory, resume_session_id)
    if resume_session_id is not None:
        state.log(f"[{clock_text()}] REATTACHED: reusing DSH session {state.session_id}")
        # permissionPresets/set names a *live* Session and refuses a cold one
        # (gateway/bad-request: no live session).  A recorded Session was
        # created through this same path with FULL_ACCESS_PRESET, so its
        # permission is already persisted in the Session log; do not try to
        # re-apply it before the next prompt activates the Session.
        state.log(
            f"[{clock_text()}] PERMISSION: {FULL_ACCESS_PRESET} (persisted on reattached session)"
        )
    else:
        state.client.set_permission(state.session_id)
        state.log(f"[{clock_text()}] PERMISSION: {FULL_ACCESS_PRESET}")
    state.model = model
    if model:
        try:
            selected = state.client.select_model(state.session_id, model)
        except Exception as exc:
            raise RuntimeError(
                f"could not select DeepSeek model {model!r} for {state.name}: {exc}"
            ) from exc
        state.log(
            f"[{clock_text()}] MODEL: {deepseek_models.PROVIDER}/{selected.get('model', model)}"
            f" ({deepseek_models.label_for(model)})"
        )
    state.before = snapshot_files(state.directory)
    state.log(f"[{clock_text()}] SESSION: {state.session_id}")
    parsed = urlparse(state.token_url)
    emit_worker_event(
        "worker_ready",
        state,
        port=state.port,
        session_id=state.session_id,
        directory=str(state.directory),
        model=state.model,
    )
    print(f"[{state.name}] DSH ready at {parsed.scheme}://{parsed.netloc}/", flush=True)
    print(f"[{state.name}] session {state.session_id}", flush=True)


def launch_chrome_tabs(
    entries: list[tuple[WorkerState, str]],
    *,
    require_preselection: bool = False,
) -> tuple[subprocess.Popen[bytes] | None, Path | None]:
    """Open DSH tabs in a dedicated Chrome window and preselect each session.

    With ``require_preselection=True`` a failure to bind each tab to its exact
    Session raises instead of opening an unpinned fallback tab.  The Manager
    window uses this so a window can never silently show a different thread.
    """
    chrome = None
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        executable = shutil.which(name)
        if executable:
            chrome = executable
            break
    if chrome is None:
        if require_preselection:
            raise RuntimeError("Chrome was not found, so a DSH window cannot be bound to its Session")
        for state, url in entries:
            webbrowser.open(url)
            print(f"[{state.name}] Chrome not found; opened the session in the default browser.", flush=True)
        return None, None
    if websocket is None:
        if require_preselection:
            raise RuntimeError(
                "Python package 'websocket-client' is missing, so a DSH window cannot be bound to its Session"
            )
        for state, url in entries:
            webbrowser.open(url)
        print("Python package 'websocket-client' is missing; opened tabs without session preselection.", flush=True)
        return None, None

    profile_dir = Path(tempfile.mkdtemp(prefix="dsh-pipeline-browser-"))
    debug_port = find_free_port(9222)
    args = [
        chrome,
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        f"--remote-debugging-port={debug_port}",
        "--remote-allow-origins=*",
        "--new-window",
        "--window-size=1200,800",
        "about:blank",
    ]
    process = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    debug_base = f"http://127.0.0.1:{debug_port}"

    deadline = time.monotonic() + 20
    pages: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        try:
            pages = requests.get(f"{debug_base}/json", timeout=2).json()
            if any(page.get("type") == "page" for page in pages):
                break
        except (requests.RequestException, ValueError):
            pass
        time.sleep(0.25)
    else:
        if require_preselection:
            close_browser(process, profile_dir)
            raise RuntimeError("Chrome did not expose a debuggable tab, so no Session could be preselected")
        print("Chrome did not expose a debuggable tab; opened tabs without session preselection.", flush=True)
        for state, url in entries:
            webbrowser.open(url)
        return process, profile_dir

    page_targets = [page for page in pages if page.get("type") == "page"]
    while len(page_targets) < len(entries):
        try:
            created = requests.put(f"{debug_base}/json/new?about:blank", timeout=5).json()
            page_targets.append(created)
        except (requests.RequestException, ValueError) as exc:
            print(f"Could not create an extra browser tab: {exc}", flush=True)
            break

    for (state, url), target in zip(entries, page_targets):
        try:
            _select_session_in_tab(target["webSocketDebuggerUrl"], url, state.session_id)
            print(f"[{state.name}] opened DSH tab and selected session {state.session_id}", flush=True)
        except Exception as exc:
            if require_preselection:
                close_browser(process, profile_dir)
                raise RuntimeError(
                    f"could not bind a DSH window to session {state.session_id!r}: {exc}"
                ) from exc
            print(f"[{state.name}] could not preselect the session in Chrome ({exc}); opening the URL directly.", flush=True)
            webbrowser.open(url)
    return process, profile_dir


def session_selection_script(session_id: str) -> str:
    """Script that makes the DSH Web app open one exact Session on page load."""
    return (
        "try { localStorage.setItem('dsh.sessions.current', "
        + json.dumps(json.dumps({"sessionId": session_id}))
        + "); } catch (error) {}"
    )


def _select_session_in_tab(websocket_url: str, token_url: str, session_id: str) -> None:
    ws = websocket.create_connection(websocket_url, timeout=20, suppress_origin=True)
    try:
        counter = 0

        def send(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            nonlocal counter
            counter += 1
            ws.send(json.dumps({"id": counter, "method": method, "params": params or {}}))
            while True:
                message = json.loads(ws.recv())
                if message.get("id") == counter:
                    return message

        send("Page.enable")
        send("Page.addScriptToEvaluateOnNewDocument", {"source": session_selection_script(session_id)})
        send("Page.navigate", {"url": token_url})
        time.sleep(0.8)
    finally:
        ws.close()


def _budget_violation(state: WorkerState, limits: WorkerLimits) -> str:
    checks = (
        ("read_image", limits.max_read_image, "image reads"),
        ("web_search", limits.max_web_search, "web searches"),
        ("web_fetch", limits.max_web_fetch, "web fetches"),
    )
    for tool, limit, label in checks:
        used = int(state.tool_counts.get(tool, 0))
        if used > limit:
            return f"{label} used {used}, limit {limit}"
    if state.heavy_artifact_count > limits.max_heavy_artifacts:
        return (
            f"chart/spreadsheet build runs used {state.heavy_artifact_count}, "
            f"limit {limits.max_heavy_artifacts}"
        )
    if state.action_count > limits.max_actions:
        return f"tool actions used {state.action_count}, limit {limits.max_actions}"
    return ""


def _stop_for_budget(state: WorkerState, reason: str) -> None:
    """Cancel the active turn when a worker crosses a token-burn limit."""
    state.status = "stopped"
    state.error = f"budget exceeded: {reason}"
    state.log(f"[{clock_text()}] STOPPED: {state.error}")
    print(f"[{state.name}] STOPPED: {state.error}", flush=True)
    try:
        if state.client is not None:
            state.client.cancel(state.session_id)
    except Exception as exc:  # pragma: no cover - defensive around the live server
        state.log(f"[{clock_text()}] CANCEL ERROR: {exc}")
    emit_worker_event("worker_status", state, status=state.status, error=state.error)


def _assistant_model(data: dict[str, Any], state: WorkerState) -> str:
    message = data.get("message")
    if isinstance(message, dict):
        source = message.get("source")
        if isinstance(source, dict) and source.get("model"):
            return str(source["model"])
    return state.model or "deepseek-flash"


def _usage_cost_usd(
    usage: dict[str, Any],
    model: str,
    pricing: dict[str, Any],
) -> float:
    record = usage_metrics.UsageRecord(
        session_id="",
        provider=deepseek_models.PROVIDER,
        model=model,
        input_tokens=int(usage.get("inputTokens") or 0),
        cache_read_tokens=int(usage.get("cacheReadTokens") or 0),
        cache_write_tokens=int(usage.get("cacheWriteTokens") or 0),
        output_tokens=int(usage.get("outputTokens") or 0),
        timestamp=time.time(),
    )
    return usage_metrics.record_cost(record, pricing) or 0.0


def monitor_worker(
    state: WorkerState,
    prompt: str,
    timeout: float,
    limits: WorkerLimits | None = None,
    run_budget: RunBudget | None = None,
) -> None:
    limits = limits or WorkerLimits()
    timeout = min(float(timeout), MAX_WORKER_TIMEOUT)
    if state.client is None:
        state.status = "failed"
        state.error = "DSH client was not initialized"
        emit_worker_event("worker_status", state, status=state.status, error=state.error)
        return

    try:
        state.log(f"[{clock_text()}] PROMPT SENT")
        state.client.prompt(state.session_id, prompt)
    except Exception as exc:
        state.status = "failed"
        state.error = f"prompt failed: {exc}"
        state.log(f"[{clock_text()}] ERROR: {state.error}")
        print(f"[{state.name}] {state.error}", flush=True)
        emit_worker_event("worker_status", state, status=state.status, error=state.error)
        return

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if run_budget is not None and run_budget.stop_event.is_set():
            _stop_for_budget(
                state, run_budget.exceeded_reason or "total budget exceeded"
            )
            return
        try:
            events = state.client.events(state.session_id)
        except Exception as exc:
            state.status = "failed"
            state.error = f"event polling failed: {exc}"
            state.log(f"[{clock_text()}] ERROR: {state.error}")
            print(f"[{state.name}] {state.error}", flush=True)
            emit_worker_event("worker_status", state, status=state.status, error=state.error)
            return

        stopped_reason = ""
        for event in events:
            seq = event.get("seq")
            if not isinstance(seq, int) or seq in state.seen_seqs:
                continue
            state.seen_seqs.add(seq)
            event_type = event.get("type")
            data = event.get("data")
            if not isinstance(data, dict):
                continue
            if event_type == "tool/call":
                name = str(data.get("name", "tool"))
                raw_arguments = data.get("arguments", "")
                raw_text = raw_arguments if isinstance(raw_arguments, str) else json.dumps(raw_arguments)
                action = summarize_tool_call(name, raw_text)
                state.action_count += 1
                state.tool_counts[name] = int(state.tool_counts.get(name, 0)) + 1
                if is_heavy_artifact_call(name, raw_text):
                    state.heavy_artifact_count += 1
                state.log_action(action)
                emit_worker_event("worker_action", state, action=action)
                print(f"[{state.name}] ACTION: {action}", flush=True)
                reason = _budget_violation(state, limits)
                if reason:
                    _stop_for_budget(state, reason)
                    stopped_reason = reason
                    break
            elif event_type == "assistant/message":
                usage = data.get("usage")
                if isinstance(usage, dict):
                    state.token_total += int(usage.get("totalTokens") or 0)
                    state.cache_read_total += int(usage.get("cacheReadTokens") or 0)
                    emit_worker_event(
                        "worker_usage",
                        state,
                        tokens=state.token_total,
                        cache_read=state.cache_read_total,
                    )
                    if limits.max_tokens > 0 and state.token_total > limits.max_tokens:
                        reason = (
                            f"tokens used {state.token_total:,}, "
                            f"limit {limits.max_tokens:,}"
                        )
                        _stop_for_budget(state, reason)
                        stopped_reason = reason
                        break
                    if run_budget is not None:
                        model = _assistant_model(data, state)
                        cost = _usage_cost_usd(usage, model, run_budget.pricing)
                        if run_budget.add(
                            int(usage.get("totalTokens") or 0), cost
                        ):
                            reason = (
                                run_budget.exceeded_reason
                                or "total budget exceeded"
                            )
                            emit_event(
                                "run_budget_exceeded",
                                source="pipeline",
                                worker=state.name,
                                message=reason,
                            )
                            _stop_for_budget(state, reason)
                            stopped_reason = reason
                            break
                text = assistant_text(data.get("message"))
                if text.strip():
                    state.final_answer = text.strip()
            elif event_type == "turn/end":
                state.turn_end = data

        if stopped_reason:
            return

        try:
            live_state = state.client.state(state.session_id)
        except Exception:
            live_state = {}
        pending = live_state.get("pendingInput", []) if isinstance(live_state, dict) else []
        if pending:
            note = f"waiting for user interaction: {', '.join(str(item) for item in pending)}"
            if note != state.pending_note:
                state.pending_note = note
                state.log(f"[{clock_text()}] {note.upper()}")
                emit_worker_event("worker_pending", state, note=note)
                print(f"[{state.name}] {note} — handle it in the DSH browser tab.", flush=True)

        if state.turn_end is not None:
            break
        time.sleep(1.0)

    if state.turn_end is None:
        state.status = "timeout"
        state.error = f"no turn/end after {timeout:.0f}s"
        state.log(f"[{clock_text()}] TIMEOUT: {state.error}")
        print(f"[{state.name}] TIMEOUT: {state.error}", flush=True)
        emit_worker_event("worker_status", state, status=state.status, error=state.error)
        return

    reason = state.turn_end.get("reason")
    kind = reason.get("kind") if isinstance(reason, dict) else "unknown"
    if kind in {"completed", "max-tokens"}:
        state.status = "completed"
    else:
        state.status = "failed"
        if kind == "error" and isinstance(reason, dict):
            error = reason.get("error")
            if isinstance(error, dict):
                state.error = str(error.get("message", "agent turn failed"))
            else:
                state.error = "agent turn failed"
        else:
            state.error = f"turn ended with {kind}"
        state.log(f"[{clock_text()}] ERROR: {state.error}")
        print(f"[{state.name}] {state.error}", flush=True)

    state.log(f"[{clock_text()}] RESULT: {state.status} (turn end: {kind})")
    if state.final_answer:
        clipped = state.final_answer if len(state.final_answer) <= 5000 else state.final_answer[:4997] + "..."
        state.log(f"[{clock_text()}] FINAL RESPONSE:\n{clipped}")
    if state.status != "completed":
        print(f"[{state.name}] finished with status {state.status}", flush=True)
    else:
        print(f"[{state.name}] completed.", flush=True)
    emit_worker_event("worker_status", state, status=state.status, error=state.error)


def same_file_contents(left: Path, right: Path) -> bool:
    try:
        if left.stat().st_size != right.stat().st_size:
            return False
        with left.open("rb") as lh, right.open("rb") as rh:
            while True:
                a = lh.read(65536)
                b = rh.read(65536)
                if a != b:
                    return False
                if not a:
                    return True
    except OSError:
        return False


def collect_results(state: WorkerState, results_dir: Path) -> None:
    after = snapshot_files(state.directory)
    changed = sorted(relative for relative, stamp in after.items() if state.before.get(relative) != stamp)
    if not changed:
        state.log(f"[{clock_text()}] COLLECT: no new or modified worker files")
    for relative in changed:
        source = state.directory / relative
        destination = results_dir / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            if destination.is_file() and same_file_contents(source, destination):
                state.log(f"[{clock_text()}] COLLECT: {relative} already exists in {results_dir} with identical content")
                continue
            destination = destination.with_name(f"{destination.stem}.{state.name}{destination.suffix}")
        shutil.copy2(source, destination)
        state.collected.append(relative)
        state.log(f"[{clock_text()}] COLLECT: {relative} -> {destination}")
        print(f"[{state.name}] collected {relative} -> {destination}", flush=True)
    state.log(f"[{clock_text()}] RUN END: {now_text()}  status={state.status}  collected={len(state.collected)}")
    emit_worker_event(
        "worker_collected",
        state,
        files=list(state.collected),
        results_dir=str(results_dir),
    )


def write_summary(results_dir: Path, work_name: str, states: list[WorkerState]) -> Path:
    """Write a machine-readable summary for the completed work item."""
    summary = {
        "work_name": work_name,
        "results_dir": str(results_dir),
        "finished_at": now_text(),
        "agents": [
            {
                "worker": state.name,
                "command": state.command,
                "session_id": state.session_id,
                "port": state.port,
                "status": state.status,
                "error": state.error,
                "collected": list(state.collected),
                "action_count": state.action_count,
                "token_total": state.token_total,
                "cache_read_total": state.cache_read_total,
                "tool_counts": dict(state.tool_counts),
                "log": str(state.log_path),
            }
            for state in states
        ],
    }
    destination = results_dir / "summary.json"
    destination.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return destination


def ask_work_name() -> str:
    print("Cereal Box multi-worker pipeline")
    print("Results from every agent are gathered under work-results/<work-name>/.\n")
    while True:
        raw = input(
            "Work name (used to find the results later under work-results/): "
        ).strip()
        if not raw:
            raise SystemExit("A work name is required; cancelled.")
        if any(sep in raw for sep in ("/", "\\", os.sep)) or raw in {".", ".."}:
            print("Please use a plain folder name (no path separators).")
            continue
        return raw


def validate_agent_count(count: int) -> int:
    """Validate a requested agent count and return it."""
    if isinstance(count, bool) or not isinstance(count, int):
        raise ValueError("agent count must be a whole number")
    if count < 1:
        raise ValueError("At least one agent is required.")
    if count > MAX_AGENTS_HARD:
        raise ValueError(
            f"At most {MAX_AGENTS_HARD} agents are allowed in one run; "
            f"{count} were requested."
        )
    return count


def agent_count_warning(agent_count: int, reason: str, context: str = "pipeline") -> str:
    """Return the plain-language warning shown before starting more than five agents."""
    location = f" ({context})" if context else ""
    return (
        f"WARNING{location}: {agent_count} agents were requested in one go, which is more than "
        f"{MAX_AGENTS_BEFORE_WARNING}. Each agent starts its own DSH server, terminal window, and "
        "browser tab, so this can exhaust desktop resources.\n"
        f"Stated reason for needing {agent_count} agents: {reason}"
    )


def confirm_agent_count(
    agent_count: int,
    reason: str,
    *,
    context: str = "pipeline",
    input_func=input,
    print_func=print,
) -> bool:
    """Warn about more than five agents and ask the user to proceed or abort.

    Returns ``True`` only when the user explicitly chooses to proceed. Five or
    fewer agents need no confirmation. An empty answer aborts.
    """
    if agent_count <= MAX_AGENTS_BEFORE_WARNING:
        return True
    print_func(agent_count_warning(agent_count, reason, context))
    while True:
        answer = input_func(
            f"Proceed with {agent_count} agents, or abort? [y/N]: "
        ).strip().lower()
        if answer in {"y", "yes", "proceed"}:
            return True
        if answer in {"", "n", "no", "abort"}:
            return False
        print_func("Please answer yes to proceed or no to abort.")


def ask_agent_count_reason(
    *,
    input_func=input,
    print_func=print,
) -> str:
    """Require a non-empty reason before launching more than five agents."""
    while True:
        reason = input_func(
            f"Why are more than {MAX_AGENTS_BEFORE_WARNING} agents needed? (required): "
        ).strip()
        if reason:
            return reason
        print_func("A reason is required when requesting more than "
                   f"{MAX_AGENTS_BEFORE_WARNING} agents. Please explain why.")


def ask_agent_count(
    *,
    input_func=input,
    print_func=print,
) -> int | None:
    """Prompt for an agent count and guard requests above the warning threshold.

    Returns the validated count, or ``None`` when the user aborts a request for
    more than five agents.
    """
    while True:
        raw = input_func(f"How many agents? [{DEFAULT_AGENT_COUNT}]: ").strip()
        if not raw:
            count = DEFAULT_AGENT_COUNT
        else:
            try:
                count = int(raw)
            except ValueError:
                print_func("Please enter a whole number.")
                continue
        try:
            count = validate_agent_count(count)
        except ValueError as exc:
            print_func(str(exc))
            continue
        break
    if count <= MAX_AGENTS_BEFORE_WARNING:
        return count
    print_func(
        f"WARNING: {count} agents requested in one go, which is more than "
        f"{MAX_AGENTS_BEFORE_WARNING}. A reason is required before starting."
    )
    reason = ask_agent_count_reason(input_func=input_func, print_func=print_func)
    if not confirm_agent_count(
        count,
        reason,
        context="direct pipeline prompt",
        input_func=input_func,
        print_func=print_func,
    ):
        return None
    return count


def ask_commands(count: int) -> list[str | None]:
    """Return one command per slot; an empty command skips that slot."""
    print("\nEnter one command per agent. Leave a command empty to skip that agent.\n")
    commands: list[str | None] = []
    for index in range(1, count + 1):
        command = input(f"Command for worker-{index} (empty to skip): ").strip()
        commands.append(command if command else None)
    if all(command is None for command in commands):
        raise SystemExit("No commands entered; cancelled.")
    return commands


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(os.environ.get("CEREAL_BOX_ROOT", Path.home() / "cereal-box")),
        help="parent cereal-box folder (default: ~/cereal-box)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=MAX_WORKER_TIMEOUT,
        help=f"maximum seconds to wait for each worker (hard cap: {MAX_WORKER_TIMEOUT:.0f})",
    )
    parser.add_argument("--serve-timeout", type=float, default=90, help="maximum seconds to wait for dh web startup (default: 90)")
    parser.add_argument(
        "--max-parallel",
        type=int,
        default=3,
        help="maximum workers running at once (1 = serial; 0 = all in parallel; default: 3)",
    )
    parser.add_argument(
        "--max-actions",
        type=int,
        default=DEFAULT_MAX_ACTIONS,
        help=f"maximum tool calls per worker (default: {DEFAULT_MAX_ACTIONS})",
    )
    parser.add_argument(
        "--max-read-image",
        type=int,
        default=DEFAULT_MAX_READ_IMAGE,
        help=f"maximum read_image calls per worker (default: {DEFAULT_MAX_READ_IMAGE})",
    )
    parser.add_argument(
        "--max-web-search",
        type=int,
        default=DEFAULT_MAX_WEB_SEARCH,
        help=f"maximum web_search calls per worker (default: {DEFAULT_MAX_WEB_SEARCH})",
    )
    parser.add_argument(
        "--max-web-fetch",
        type=int,
        default=DEFAULT_MAX_WEB_FETCH,
        help=f"maximum web_fetch calls per worker (default: {DEFAULT_MAX_WEB_FETCH})",
    )
    parser.add_argument(
        "--max-heavy-artifacts",
        type=int,
        default=DEFAULT_MAX_HEAVY_ARTIFACTS,
        help=(
            "maximum chart/spreadsheet build calls per worker "
            f"(default: {DEFAULT_MAX_HEAVY_ARTIFACTS})"
        ),
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=DEFAULT_MAX_TOKENS,
        help=f"maximum total tokens per worker (default: {DEFAULT_MAX_TOKENS:,})",
    )
    parser.add_argument(
        "--total-budget-mode",
        choices=("cost", "tokens"),
        default="cost",
        help="limit the whole run by estimated cost or by total tokens (default: cost)",
    )
    parser.add_argument(
        "--total-budget",
        type=float,
        default=DEFAULT_TOTAL_BUDGET,
        help=(
            "total run budget: currency amount in cost mode, or absolute token "
            f"count in tokens mode (default: {DEFAULT_TOTAL_BUDGET})"
        ),
    )
    parser.add_argument(
        "--budget-currency",
        choices=("USD", "CNY"),
        default=DEFAULT_BUDGET_CURRENCY,
        help="currency for cost-mode total budget (default: USD)",
    )
    parser.add_argument(
        "--cny-rate",
        type=float,
        default=DEFAULT_CNY_RATE,
        help=f"USD to CNY conversion rate for cost-mode budgets (default: {DEFAULT_CNY_RATE})",
    )
    parser.add_argument("--no-browser", action="store_true", help="do not open browser tabs")
    parser.add_argument(
        "--keep-open",
        action="store_true",
        help="leave terminals and browser tabs open after the run (default: close them)",
    )
    parser.add_argument(
        "--events",
        action="store_true",
        help="emit prefixed JSON event lines for the station GUI",
    )
    parser.add_argument(
        "--model",
        default=deepseek_models.DEFAULT_CHOICE,
        choices=("", *deepseek_models.MODEL_IDS),
        help=(
            "DeepSeek model applied to every worker Session through DSH "
            "session/selectModel (default: leave the DSH profile default in place)"
        ),
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    set_event_mode(args.events)
    timeout = min(float(args.timeout), MAX_WORKER_TIMEOUT)
    limits = WorkerLimits(
        max_actions=max(1, args.max_actions),
        max_read_image=max(0, args.max_read_image),
        max_web_search=max(0, args.max_web_search),
        max_web_fetch=max(0, args.max_web_fetch),
        max_heavy_artifacts=max(0, args.max_heavy_artifacts),
        max_tokens=max(0, args.max_tokens),
    )
    run_budget = RunBudget(
        mode=args.total_budget_mode,
        limit=max(0.0, float(args.total_budget)),
        currency=args.budget_currency.upper(),
        cny_rate=max(0.01, float(args.cny_rate)),
        pricing=usage_metrics.load_pricing(),
    )

    root = args.root.expanduser().resolve()
    if not root.is_dir():
        raise SystemExit(f"cereal-box folder does not exist: {root}")
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        raise SystemExit("No graphical display found; terminal windows and browser tabs need DISPLAY/WAYLAND_DISPLAY.")

    work_name = ask_work_name()
    agent_count = ask_agent_count()
    if agent_count is None:
        print("Aborted by user; no agents were started.")
        return 1
    raw_commands = ask_commands(agent_count)
    commands = [command for command in raw_commands if command is not None]

    results_dir = root / "work-results" / work_name
    results_dir.mkdir(parents=True, exist_ok=True)

    states: list[WorkerState] = []
    next_port = 3081
    for index, command in enumerate(commands, start=1):
        name = f"worker-{index}"
        port = find_free_port(next_port)
        states.append(
            WorkerState(
                name=name,
                directory=root / name,
                port=port,
                command=command,
                clean_worker_dir=True,
            )
        )
        next_port = port + 1

    print(f"\nRoot folder: {root}")
    print(f"Work name:   {work_name}")
    print(f"Results dir: {results_dir}")
    print(f"Agents:      {len(states)} of {agent_count} requested")
    parallel_limit = args.max_parallel
    if parallel_limit <= 0:
        parallel_limit = len(states)
    parallel_limit = max(1, min(parallel_limit, len(states)))
    print(f"Parallel:    up to {parallel_limit} worker(s) at once")
    token_limit_text = (
        f"{limits.max_tokens / 1_000_000:.1f}M tokens"
        if limits.max_tokens > 0
        else "no per-worker token cap"
    )
    print(
        "Per-worker limits: "
        f"{limits.max_actions} actions, {limits.max_read_image} images, "
        f"{limits.max_web_search} searches, {limits.max_web_fetch} fetches, "
        f"{limits.max_heavy_artifacts} chart/table builds, "
        f"{token_limit_text}, {timeout:.0f}s timeout"
    )
    print(f"Total budget:       {run_budget.describe()}")
    for state in states:
        print(f"  {state.name}: {state.directory}  ->  port {state.port}")
    emit_event(
        "pipeline_started",
        source="pipeline",
        work_name=work_name,
        results_dir=str(results_dir),
        agent_count=len(states),
        max_parallel=parallel_limit,
        total_budget_mode=run_budget.mode,
        total_budget=run_budget.limit,
        budget_currency=run_budget.currency,
        root=str(root),
        workers=[
            {"worker": state.name, "command": state.command, "port": state.port, "directory": str(state.directory)}
            for state in states
        ],
    )

    browser_process: subprocess.Popen[bytes] | None = None
    browser_profile: Path | None = None

    try:
        try:
            for state in states:
                print(f"[pipeline] creating {state.name} at {state.directory}", flush=True)
                start_worker(state, results_dir, args.serve_timeout, model=args.model)
                state.log(f"[{clock_text()}] WORKER CREATED: {state.name}")
        except Exception as exc:
            print(f"\nStartup failed: {exc}", file=sys.stderr)
            emit_event("pipeline_finished", source="pipeline", exit_code=1, error=f"startup failed: {exc}", states=[])
            return 1

        if not args.no_browser:
            try:
                browser_process, browser_profile = launch_chrome_tabs([(state, state.token_url) for state in states])
            except Exception as exc:
                print(f"Could not open browser tabs: {exc}", flush=True)
                for state in states:
                    webbrowser.open(state.token_url)
        if browser_profile is not None:
            print(f"Chrome tab profile: {browser_profile}", flush=True)

        semaphore = threading.Semaphore(parallel_limit)

        def run_monitor(state: WorkerState) -> None:
            prompt = build_prompt(state.command, state.directory, results_dir, limits)
            if run_budget.stop_event.is_set():
                _stop_for_budget(
                    state, run_budget.exceeded_reason or "total budget exceeded"
                )
                return
            with semaphore:
                if run_budget.stop_event.is_set():
                    _stop_for_budget(
                        state, run_budget.exceeded_reason or "total budget exceeded"
                    )
                    return
                monitor_worker(state, prompt, timeout, limits, run_budget)

        threads: list[threading.Thread] = []
        for state in states:
            thread = threading.Thread(
                target=run_monitor,
                args=(state,),
                name=f"monitor-{state.name}",
                daemon=True,
            )
            thread.start()
            threads.append(thread)
        for thread in threads:
            thread.join()

        print()
        for state in states:
            try:
                collect_results(state, results_dir)
            except Exception as exc:
                state.error = f"result collection failed: {exc}"
                state.log(f"[{clock_text()}] ERROR: {state.error}")
                print(f"[{state.name}] {state.error}", file=sys.stderr, flush=True)

        summary_path = write_summary(results_dir, work_name, states)
        print(f"Summary written: {summary_path}")

        print("\nSummary:")
        for state in states:
            print(f"  {state.name}: {state.status}" + (f" ({state.error})" if state.error else ""))
            print(f"    log: {state.log_path}")
            if state.collected:
                print(f"    collected: {', '.join(state.collected)}")
        print(f"\nResults folder: {results_dir}")

        if args.keep_open:
            print("\n--keep-open set: leaving terminals and browser tabs open for inspection.")
        else:
            print("\nClosing DSH servers, terminal windows, and browser tabs...")
        exit_code = 0 if all(state.status == "completed" for state in states) else 1
        emit_event(
            "pipeline_finished",
            source="pipeline",
            exit_code=exit_code,
            work_name=work_name,
            results_dir=str(results_dir),
            states=[
                {
                    "worker": state.name,
                    "status": state.status,
                    "error": state.error,
                    "session_id": state.session_id,
                    "port": state.port,
                    "collected": list(state.collected),
                    "command": state.command,
                }
                for state in states
            ],
        )
        return exit_code
    finally:
        if not args.keep_open:
            for state in states:
                kill_port_listeners(state.port)
                close_terminal(state.terminal_process)
            close_browser(browser_process, browser_profile)


if __name__ == "__main__":
    raise SystemExit(main())
