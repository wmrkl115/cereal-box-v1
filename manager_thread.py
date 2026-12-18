#!/usr/bin/env python3
"""Durable DSH session identity for the Cereal Box manager.

A "thread" here is one DSH Session (the conversation shown in the DSH Web
window) and an "agent window" is a DSH Web browser window/tab bound to that
Session through ``dsh.sessions.current``.  The Manager must use one and only
one Session for the whole Cereal Box run; workers keep their own Sessions.

Why this needs care
-------------------
``session/create`` is a draft creator, not an "open existing conversation"
operation.  With a directory (or no ``sessionId``) it always creates a new
Session.  With a named ``sessionId`` it reuses only a *blank* Session; once a
turn has started it leaves that Session alone and creates a different one.
Re-calling ``create`` when reattaching to the Manager window would therefore
silently fork the Manager's conversation.  This module creates the Manager
Session exactly once and persists its id, then every later Manager operation
uses that stored id with ``session/state`` and ``session/prompt`` (which
resume a cold Session) instead of calling ``create`` again.

State file
----------
``Manager/manager-thread.json`` holds ``run_id``, ``session_id``, ``cwd`` and
timestamps.  It is scoped to one Cereal Box run: a fresh run uses a fresh
``run_id`` and never adopts a previous run's id.  An explicit
``--reuse-manager-thread`` run may load a recorded file and reattach, but it
still never calls ``create`` for a recorded Session; a missing recorded
Session is an error rather than a silent new thread.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

THREAD_STATE_FILE = "manager-thread.json"
THREAD_STATE_VERSION = 1


class ManagerThreadError(RuntimeError):
    """The Manager thread could not be created, found, or safely reattached."""


class ManagerSessionClient(Protocol):
    """The small part of :class:`pipeline.DSHClient` this module needs."""

    def create_session(self, cwd: Path, session_id: str | None = None) -> str:
        ...

    def session_exists(self, session_id: str) -> bool:
        ...


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class ManagerThread:
    """One Manager DSH Session identity, persisted under the Manager folder."""

    manager_dir: Path
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    session_id: str = ""
    created_at: str = field(default_factory=_now_text)
    updated_at: str = field(default_factory=_now_text)

    @property
    def state_path(self) -> Path:
        return self.manager_dir / THREAD_STATE_FILE

    @classmethod
    def new_run(cls, manager_dir: Path) -> "ManagerThread":
        """Return a new run-scoped identity with no Session yet.

        A previous run's state file is deliberately not adopted.  It is left
        untouched until this run binds its own Session, so a failure before
        that point does not destroy the previous record.
        """
        return cls(manager_dir=Path(manager_dir))

    @classmethod
    def load(cls, manager_dir: Path) -> "ManagerThread":
        """Load the recorded identity, or raise if it is absent or unusable."""
        manager_dir = Path(manager_dir)
        path = manager_dir / THREAD_STATE_FILE
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise ManagerThreadError(f"no Manager thread state at {path}") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise ManagerThreadError(f"cannot read Manager thread state at {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ManagerThreadError(f"Manager thread state at {path} is not a JSON object")
        session_id = raw.get("session_id")
        run_id = raw.get("run_id")
        if not isinstance(session_id, str) or not session_id.strip():
            raise ManagerThreadError(f"Manager thread state at {path} has no session_id")
        if not isinstance(run_id, str) or not run_id.strip():
            raise ManagerThreadError(f"Manager thread state at {path} has no run_id")
        recorded_cwd = raw.get("cwd")
        if isinstance(recorded_cwd, str) and recorded_cwd:
            try:
                same_directory = Path(recorded_cwd).resolve() == manager_dir.resolve()
            except OSError:
                same_directory = False
            if not same_directory:
                raise ManagerThreadError(
                    f"Manager thread state at {path} belongs to {recorded_cwd}, not {manager_dir}"
                )
        created_at = raw.get("created_at")
        updated_at = raw.get("updated_at")
        return cls(
            manager_dir=manager_dir,
            run_id=run_id,
            session_id=session_id,
            created_at=created_at if isinstance(created_at, str) else _now_text(),
            updated_at=updated_at if isinstance(updated_at, str) else _now_text(),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": THREAD_STATE_VERSION,
            "run_id": self.run_id,
            "session_id": self.session_id,
            "cwd": str(self.manager_dir),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def save(self) -> None:
        """Atomically write the state file beside the Manager's logs."""
        if not self.session_id:
            raise ManagerThreadError("refusing to save a Manager thread without a session_id")
        self.manager_dir.mkdir(parents=True, exist_ok=True)
        self.updated_at = _now_text()
        payload = json.dumps(self.as_dict(), ensure_ascii=False, indent=2) + "\n"
        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{THREAD_STATE_FILE}.",
            suffix=".tmp",
            dir=str(self.manager_dir),
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.state_path)
        except BaseException:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise

    def bind(self, session_id: str) -> str:
        """Record the Session this run's Manager uses."""
        if not isinstance(session_id, str) or not session_id.strip():
            raise ManagerThreadError("Manager session id must be a non-empty string")
        self.session_id = session_id.strip()
        self.save()
        return self.session_id

    def attach(self, client: ManagerSessionClient, *, allow_create: bool) -> str:
        """Return this run's Manager Session id.

        If a Session is already recorded it is checked with ``session/state``
        and reused.  It is never passed to ``create_session``; that would fork
        the thread once the Session has started.  A recorded Session that is
        gone is always an error, even when ``allow_create`` is true, so a
        reattach can never silently become a different thread.  Start a new
        run with :meth:`new_run` instead.  For a brand-new run there is no
        recorded Session, so ``allow_create`` must be true and exactly one
        Session is created.
        """
        if self.session_id:
            if client.session_exists(self.session_id):
                return self.session_id
            raise ManagerThreadError(
                f"recorded Manager session {self.session_id!r} no longer exists; "
                "refusing to silently create a different thread"
            )
        if not allow_create:
            raise ManagerThreadError(
                "no Manager session has been created yet; a new run must create one"
            )
        return self._create(client)

    def _create(self, client: ManagerSessionClient) -> str:
        session_id = client.create_session(self.manager_dir)
        if not isinstance(session_id, str) or not session_id.strip():
            raise ManagerThreadError("DSH session/create returned no session id")
        return self.bind(session_id)

    def resume(self, client: ManagerSessionClient) -> str:
        """Reattach to the recorded Session without ever creating a new one."""
        return self.attach(client, allow_create=False)
