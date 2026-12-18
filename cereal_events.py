#!/usr/bin/env python3
"""Structured event stream shared by init.py, pipeline.py and the station GUI.

The console scripts keep their human-readable stdout.  When ``--events`` is
given they additionally emit one JSON object per line, prefixed with
``EVENT_PREFIX``.  The GUI reads the same stream by running ``init.py`` with
``--events``.  The prefix keeps the structured stream distinguishable from
ordinary log lines and keeps the old terminal behaviour unchanged.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from typing import Any


EVENT_PREFIX = "@@CEREALBOX_EVENT@@ "

_lock = threading.Lock()
_enabled = False


def set_event_mode(enabled: bool = True) -> None:
    """Enable or disable structured event emission for this process."""
    global _enabled
    _enabled = enabled


def event_mode() -> bool:
    return _enabled


def emit_event(event: str, *, source: str = "init", **fields: Any) -> None:
    """Print one structured event line when event mode is enabled."""
    if not _enabled:
        return
    payload: dict[str, Any] = {"event": event, "source": source, "ts": time.time()}
    payload.update(fields)
    try:
        line = EVENT_PREFIX + json.dumps(payload, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return
    with _lock:
        try:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
        except (BrokenPipeError, OSError):
            pass


def parse_event_line(line: str) -> dict[str, Any] | None:
    """Return the event carried by *line*, or ``None`` for a plain log line."""
    if not line.startswith(EVENT_PREFIX):
        return None
    try:
        payload = json.loads(line[len(EVENT_PREFIX):])
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("event"), str):
        return None
    return payload


def format_event_payload(event: str, *, source: str = "init", **fields: Any) -> str:
    """Return a full prefixed event line without printing it (useful in tests)."""
    payload: dict[str, Any] = {"event": event, "source": source, "ts": time.time()}
    payload.update(fields)
    return EVENT_PREFIX + json.dumps(payload, ensure_ascii=False, default=str)
