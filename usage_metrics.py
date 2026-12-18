#!/usr/bin/env python3
"""Token usage, estimated cost and usage-rate metrics for the Cereal Box dashboard.

The numbers come from the same DSH session logs that DSH itself uses for its
Stats view.  Every model call DSH records leaves an ``assistant/message`` record
with a ``usage`` object (uncached input, cache read, cache write, output) and a
``source`` naming the provider/model.  Summing those records is exactly how DSH
computes ``rows.tokenUsage.val.totals`` in its session project cache, so the
dashboard totals can be checked against DSH's own numbers.

Source files live under ``$DSH_HOME/sessions/<workspace>/<session-id>/`` as
``session.v4.jsonl`` or ``session.v4.jsonl.zstd``.  They are read-only here; no
existing logging is changed.

Cost is an *estimate*: DeepSeek list prices in USD per 1M tokens, with separate
off-peak/peak rates (DeepSeek doubles prices during 01:00-04:00 and 06:00-10:00
UTC, Monday-Friday).  Chinese public holidays are not modelled, so a weekday
holiday can be over-estimated as peak.  Override prices with the
``CEREALBOX_PRICING`` environment variable, a JSON object::

    {"deepseek-flash": {"input": 0.30, "cache_read": 0.006, "output": 1.20}}

Each value may be a number (same rate all day) or ``[off_peak, peak]``.  Models
without a price are reported but not included in the estimate.

Run ``python3 usage_metrics.py --session <session-id>`` for a text table (or
``--json``) that can be compared with DSH's own session stats.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence


WINDOW_SECONDS = 60.0
MISSING = "n/a"

# USD per 1M tokens: (off_peak, peak).
# deepseek-flash == DeepSeek-V4.1-Flash (served model); deepseek-v4-pro is the
# other current DeepSeek model.  Sources checked 2026-12-18 at
# https://api-docs.deepseek.com/quick_start/pricing ("off-peak" is half of
# "peak").  Legacy aliases are billed at the Flash price per the same page.
DEFAULT_PRICING: dict[str, dict[str, tuple[float, float]]] = {
    "deepseek-flash": {
        "input": (0.15, 0.30),
        "cache_read": (0.003, 0.006),
        "output": (0.60, 1.20),
    },
    "deepseek-v4-flash": {
        "input": (0.15, 0.30),
        "cache_read": (0.003, 0.006),
        "output": (0.60, 1.20),
    },
    "deepseek-v4-flash-vision-exp": {
        "input": (0.15, 0.30),
        "cache_read": (0.003, 0.006),
        "output": (0.60, 1.20),
    },
    "deepseek-chat": {
        "input": (0.15, 0.30),
        "cache_read": (0.003, 0.006),
        "output": (0.60, 1.20),
    },
    "deepseek-reasoner": {
        "input": (0.15, 0.30),
        "cache_read": (0.003, 0.006),
        "output": (0.60, 1.20),
    },
    "deepseek-v4-pro": {
        "input": (0.66, 1.32),
        "cache_read": (0.022, 0.044),
        "output": (1.98, 3.96),
    },
}


# --------------------------------------------------------------------------
# Pricing
# --------------------------------------------------------------------------
def dsh_home() -> Path:
    """Return the DSH home directory (``$DSH_HOME``, else ``~/.dsh``)."""
    configured = os.environ.get("DSH_HOME")
    return Path(configured).expanduser() if configured else Path("~/.dsh").expanduser()


def _normalise_model(model: str) -> str:
    value = str(model or "").strip().lower()
    # Accept provider-qualified names such as "deepseek-official/deepseek-flash".
    if "/" in value:
        value = value.rsplit("/", 1)[-1]
    return value


def _price_pair(value: Any) -> tuple[float, float] | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return (float(value), float(value))
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            return (float(value[0]), float(value[1]))
        except (TypeError, ValueError):
            return None
    return None


def load_pricing(overrides: dict[str, Any] | None = None) -> dict[str, dict[str, tuple[float, float]]]:
    """Return the effective price table, merging defaults, env and *overrides*."""
    table: dict[str, dict[str, tuple[float, float]]] = {
        model: dict(rates) for model, rates in DEFAULT_PRICING.items()
    }
    layers: list[dict[str, Any]] = []
    raw = os.environ.get("CEREALBOX_PRICING", "").strip()
    if raw:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                layers.append(loaded)
        except (TypeError, ValueError):
            pass
    if overrides:
        layers.append(overrides)
    for layer in layers:
        for model, rates in layer.items():
            if not isinstance(rates, dict):
                continue
            key = _normalise_model(model)
            target = table.setdefault(key, {})
            for bucket in ("input", "cache_read", "output"):
                pair = _price_pair(rates.get(bucket))
                if pair is not None:
                    target[bucket] = pair
    return table


def is_peak_time(timestamp: float | None) -> bool:
    """Return whether *timestamp* falls in DeepSeek's peak window (UTC).

    Peak is 01:00-04:00 and 06:00-10:00 UTC, Monday-Friday.  Unknown timestamps
    are treated as peak (the more expensive, conservative assumption).
    """
    if timestamp is None or timestamp <= 0:
        return True
    moment = datetime.fromtimestamp(float(timestamp), tz=timezone.utc)
    if moment.weekday() >= 5:
        return False
    return 1 <= moment.hour < 4 or 6 <= moment.hour < 10


def record_cost(record: "UsageRecord", pricing: dict[str, dict[str, tuple[float, float]]]) -> float | None:
    """Return the estimated USD cost of one model call, or ``None`` if unpriced."""
    rates = pricing.get(_normalise_model(record.model))
    if not rates:
        return None
    peak = is_peak_time(record.timestamp)
    index = 1 if peak else 0
    cost = 0.0
    cost += record.input_tokens * rates["input"][index]
    cost += record.cache_read_tokens * rates["cache_read"][index]
    cost += record.cache_write_tokens * rates["input"][index]
    cost += record.output_tokens * rates["output"][index]
    return cost / 1_000_000.0


# --------------------------------------------------------------------------
# Session log parsing
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class UsageRecord:
    """One model call as DSH recorded it."""

    session_id: str
    provider: str
    model: str
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    timestamp: float = 0.0

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
            + self.output_tokens
        )


def _int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def parse_session_lines(lines: Iterable[str], session_id: str) -> list[UsageRecord]:
    """Extract usage records from DSH session JSONL lines (Tk-free, testable)."""
    records: list[UsageRecord] = []
    current_provider = ""
    current_model = ""
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        kind = entry.get("type")
        data = entry.get("data")
        if not isinstance(data, dict):
            continue
        if kind == "request/header":
            header = data.get("header")
            config = header.get("config") if isinstance(header, dict) else None
            if isinstance(config, dict):
                if config.get("provider"):
                    current_provider = str(config["provider"])
                if config.get("model"):
                    current_model = str(config["model"])
            continue
        if kind == "request/context":
            if data.get("provider"):
                current_provider = str(data["provider"])
            if data.get("model"):
                current_model = str(data["model"])
            continue
        if kind != "assistant/message":
            continue
        usage = data.get("usage")
        if not isinstance(usage, dict):
            continue
        message = data.get("message")
        source = message.get("source") if isinstance(message, dict) else None
        provider = current_provider
        model = current_model
        if isinstance(source, dict):
            if source.get("provider"):
                provider = str(source["provider"])
            if source.get("model"):
                model = str(source["model"])
        record = UsageRecord(
            session_id=session_id,
            provider=provider,
            model=model or "unknown",
            input_tokens=_int(usage.get("inputTokens")),
            cache_read_tokens=_int(usage.get("cacheReadTokens")),
            cache_write_tokens=_int(usage.get("cacheWriteTokens")),
            output_tokens=_int(usage.get("outputTokens")),
            timestamp=_seconds(entry.get("time")),
        )
        if record.total_tokens:
            records.append(record)
    return records


def _seconds(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number > 1e11:  # milliseconds (DSH writes epoch ms)
        number /= 1000.0
    return number


class UsageReadError(RuntimeError):
    """Raised when a DSH session log exists but cannot be read."""


def decompress_zstd(path: Path) -> bytes:
    """Return the decompressed bytes of a (possibly multi-frame) zstd file."""
    data = path.read_bytes()
    try:
        import zstandard  # type: ignore

        reader = zstandard.ZstdDecompressor().stream_reader(io.BytesIO(data))
        return reader.read()
    except ImportError:
        pass
    except Exception as exc:  # pragma: no cover - depends on optional module
        raise UsageReadError(f"could not decompress {path}: {exc}") from exc
    try:
        completed = subprocess.run(
            ["zstd", "-dc", "--quiet", str(path)],
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise UsageReadError(f"zstd is not available to read {path.name}: {exc}") from exc
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip()
        raise UsageReadError(f"zstd failed on {path.name}: {detail or 'unknown error'}")
    return completed.stdout


def read_session_file(path: Path) -> list[str]:
    """Return the JSONL lines of a plain or zstd-compressed DSH session log."""
    name = path.name.lower()
    if name.endswith(".zstd") or name.endswith(".zst"):
        raw = decompress_zstd(path)
    else:
        raw = path.read_bytes()
    return raw.decode("utf-8", "replace").splitlines()


def find_session_file(session_id: str, home: Path | None = None) -> Path | None:
    """Locate the DSH session log for *session_id* under ``$DSH_HOME/sessions``."""
    session_id = str(session_id or "").strip()
    if not session_id or "/" in session_id or "\\" in session_id or ".." in session_id:
        return None
    root = (home or dsh_home()) / "sessions"
    if not root.is_dir():
        return None
    candidates: list[Path] = []
    try:
        for path in root.glob(f"*/{session_id}/session*.jsonl*"):
            if path.is_file():
                candidates.append(path)
    except OSError:
        return None
    if not candidates:
        return None
    # Prefer the current v4 zstd log when several formats exist.
    candidates.sort(key=lambda p: ("v4" not in p.name, "zstd" not in p.name, p.name))
    return candidates[0]


def dsh_recorded_totals(
    session_id: str, home: Path | None = None
) -> dict[str, int] | None:
    """Return DSH's own token totals from its session project cache, if present.

    DSH stores ``rows.tokenUsage.val.totals`` in
    ``$DSH_HOME/storages/session_projcache/sessions/<session-id>.json``.  Those
    are the numbers DSH's Stats view starts from, so they are the reference for
    checking the dashboard totals.
    """
    session_id = str(session_id or "").strip()
    if not session_id or "/" in session_id or "\\" in session_id or ".." in session_id:
        return None
    cache = (home or dsh_home()) / "storages" / "session_projcache" / "sessions" / f"{session_id}.json"
    try:
        payload = json.loads(cache.read_text(encoding="utf-8"))
        rows = payload["record"]["rows"]
        totals = rows["tokenUsage"]["val"]["totals"]
    except (OSError, TypeError, ValueError, KeyError):
        return None
    return {
        "uncached_input_tokens": _int(totals.get("uncachedInputTokens")),
        "cache_read_tokens": _int(totals.get("cacheReadTokens")),
        "cache_write_tokens": _int(totals.get("cacheWriteTokens")),
        "output_tokens": _int(totals.get("outputTokens")),
        "total_tokens": _int(totals.get("uncachedInputTokens"))
        + _int(totals.get("cacheReadTokens"))
        + _int(totals.get("cacheWriteTokens"))
        + _int(totals.get("outputTokens")),
    }


# --------------------------------------------------------------------------
# Aggregates
# --------------------------------------------------------------------------
@dataclass
class ModelUsage:
    model: str
    provider: str = ""
    calls: int = 0
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    unpriced_calls: int = 0

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
            + self.output_tokens
        )

    @property
    def priced(self) -> bool:
        return self.unpriced_calls < self.calls


@dataclass
class UsageSnapshot:
    """Everything the dashboard needs, computed at one point in time."""

    models: list[ModelUsage] = field(default_factory=list)
    total_tokens: int = 0
    total_calls: int = 0
    total_cost: float = 0.0
    unpriced_calls: int = 0
    unpriced_tokens: int = 0
    first_ts: float | None = None
    last_ts: float | None = None
    window_seconds: float = WINDOW_SECONDS
    window_tokens: int = 0
    window_cost: float = 0.0
    tokens_per_minute: float = 0.0
    cost_per_hour: float = 0.0
    average_tokens_per_minute: float = 0.0
    sessions: list[str] = field(default_factory=list)
    missing_sessions: list[str] = field(default_factory=list)
    now: float = 0.0

    @property
    def has_data(self) -> bool:
        return self.total_calls > 0

    @property
    def cost_complete(self) -> bool:
        return self.unpriced_calls == 0


def summarise_records(
    records: Sequence[UsageRecord],
    *,
    pricing: dict[str, dict[str, tuple[float, float]]] | None = None,
    now: float | None = None,
    window_seconds: float = WINDOW_SECONDS,
    sessions: Sequence[str] = (),
    missing_sessions: Sequence[str] = (),
) -> UsageSnapshot:
    """Aggregate records into a :class:`UsageSnapshot` (pure function)."""
    table = pricing if pricing is not None else load_pricing()
    now = time.time() if now is None else float(now)
    window_seconds = max(1.0, float(window_seconds))

    per_model: dict[tuple[str, str], ModelUsage] = {}
    window_tokens = 0
    window_cost = 0.0
    total_tokens = 0
    total_cost = 0.0
    unpriced_calls = 0
    unpriced_tokens = 0
    first_ts: float | None = None
    last_ts: float | None = None
    window_start = now - window_seconds

    for record in records:
        key = (_normalise_model(record.model), record.provider)
        usage = per_model.get(key)
        if usage is None:
            usage = ModelUsage(model=record.model, provider=record.provider)
            per_model[key] = usage
        usage.calls += 1
        usage.input_tokens += record.input_tokens
        usage.cache_read_tokens += record.cache_read_tokens
        usage.cache_write_tokens += record.cache_write_tokens
        usage.output_tokens += record.output_tokens

        tokens = record.total_tokens
        total_tokens += tokens
        cost = record_cost(record, table)
        if cost is None:
            usage.unpriced_calls += 1
            unpriced_calls += 1
            unpriced_tokens += tokens
        else:
            usage.cost_usd += cost
            total_cost += cost
            if record.timestamp >= window_start:
                window_cost += cost
        if record.timestamp >= window_start:
            window_tokens += tokens
        if record.timestamp:
            if first_ts is None or record.timestamp < first_ts:
                first_ts = record.timestamp
            if last_ts is None or record.timestamp > last_ts:
                last_ts = record.timestamp

    models = sorted(per_model.values(), key=lambda m: (-m.total_tokens, m.model.lower()))

    effective_window = window_seconds
    if first_ts is not None:
        # Do not annualise a window that only started when the first usage did.
        effective_window = max(1.0, min(window_seconds, now - first_ts))
    tokens_per_minute = window_tokens * 60.0 / effective_window
    cost_per_hour = window_cost * 3600.0 / effective_window
    average_tokens_per_minute = 0.0
    if first_ts is not None and last_ts is not None and last_ts > first_ts:
        average_tokens_per_minute = total_tokens * 60.0 / (last_ts - first_ts)

    return UsageSnapshot(
        models=models,
        total_tokens=total_tokens,
        total_calls=sum(m.calls for m in models),
        total_cost=total_cost,
        unpriced_calls=unpriced_calls,
        unpriced_tokens=unpriced_tokens,
        first_ts=first_ts,
        last_ts=last_ts,
        window_seconds=window_seconds,
        window_tokens=window_tokens,
        window_cost=window_cost,
        tokens_per_minute=tokens_per_minute,
        cost_per_hour=cost_per_hour,
        average_tokens_per_minute=average_tokens_per_minute,
        sessions=list(sessions),
        missing_sessions=list(missing_sessions),
        now=now,
    )


class UsageTracker:
    """Incrementally read DSH session logs and expose a live snapshot.

    ``refresh(session_ids)`` is cheap when the log files did not change: parsed
    records are cached by ``(path, mtime, size)``.  The tracker keeps no state
    on disk and never writes to DSH logs.
    """

    def __init__(
        self,
        home: Path | str | None = None,
        *,
        pricing: dict[str, Any] | None = None,
        window_seconds: float = WINDOW_SECONDS,
    ) -> None:
        self.home = Path(home).expanduser() if home else None
        self.pricing = load_pricing(pricing)
        self.window_seconds = window_seconds
        self._path_cache: dict[str, Path] = {}
        self._parse_cache: dict[Path, tuple[int, int, list[UsageRecord]]] = {}
        self._snapshot = UsageSnapshot(now=time.time())

    @property
    def snapshot(self) -> UsageSnapshot:
        return self._snapshot

    def reset(self) -> None:
        """Forget the current snapshot (used when a new run starts)."""
        self._snapshot = UsageSnapshot(now=time.time())
        self._path_cache.clear()

    def _session_path(self, session_id: str) -> Path | None:
        cached = self._path_cache.get(session_id)
        if cached is not None and cached.is_file():
            return cached
        path = find_session_file(session_id, self.home)
        if path is not None:
            self._path_cache[session_id] = path
        return path

    def _records_for(self, session_id: str, path: Path) -> list[UsageRecord]:
        try:
            stat = path.stat()
        except OSError:
            return []
        signature = (stat.st_mtime_ns, stat.st_size)
        cached = self._parse_cache.get(path)
        if cached is not None and cached[0] == signature[0] and cached[1] == signature[1]:
            records = cached[2]
            # Session id is part of the cache key in practice (one file per
            # session); keep the requested id on the returned records.
            if records and records[0].session_id == session_id:
                return records
        lines = read_session_file(path)
        records = parse_session_lines(lines, session_id)
        self._parse_cache[path] = (signature[0], signature[1], records)
        return records

    def refresh(self, session_ids: Iterable[str], now: float | None = None) -> UsageSnapshot:
        """Re-read changed session logs and rebuild the aggregate snapshot."""
        now = time.time() if now is None else float(now)
        seen: set[str] = set()
        ordered: list[str] = []
        for session_id in session_ids:
            value = str(session_id or "").strip()
            if value and value not in seen:
                seen.add(value)
                ordered.append(value)

        records: list[UsageRecord] = []
        found: list[str] = []
        missing: list[str] = []
        for session_id in ordered:
            path = self._session_path(session_id)
            if path is None:
                missing.append(session_id)
                continue
            try:
                found_records = self._records_for(session_id, path)
            except (OSError, UsageReadError):
                missing.append(session_id)
                continue
            found.append(session_id)
            records.extend(found_records)

        self._snapshot = summarise_records(
            records,
            pricing=self.pricing,
            now=now,
            window_seconds=self.window_seconds,
            sessions=found,
            missing_sessions=missing,
        )
        return self._snapshot


# --------------------------------------------------------------------------
# Formatting helpers shared by the GUI and CLI
# --------------------------------------------------------------------------
def format_tokens(value: float | int) -> str:
    return f"{int(round(value)):,}"


def format_cost(value: float | None, *, complete: bool = True) -> str:
    if value is None or not complete:
        if value is None or value == 0:
            return MISSING
        return f"≥ ${value:,.4f}"
    if value == 0:
        return "$0.0000"
    if abs(value) < 0.01:
        return f"${value:.4f}"
    if abs(value) < 1:
        return f"${value:.3f}"
    return f"${value:,.2f}"


def format_rate(value: float) -> str:
    return f"{format_tokens(value)} tok/min"


# --------------------------------------------------------------------------
# CLI / verification
# --------------------------------------------------------------------------
def _snapshot_from_session(session_id: str, home: Path | None, now: float | None) -> UsageSnapshot:
    tracker = UsageTracker(home)
    return tracker.refresh([session_id], now=now)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--session", action="append", default=[], help="DSH session id to include (repeatable)")
    parser.add_argument("--dsh-home", type=Path, default=None, help="DSH home (default: $DSH_HOME or ~/.dsh)")
    parser.add_argument("--json", action="store_true", help="print the snapshot as JSON")
    parser.add_argument(
        "--check-dsh",
        action="store_true",
        help="compare totals with DSH's own session projcache and exit 1 on mismatch",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    sessions = list(args.session)
    if not sessions:
        parser.error("provide at least one --session")
    tracker = UsageTracker(args.dsh_home)
    snapshot = tracker.refresh(sessions)
    if args.check_dsh:
        failures: list[str] = []
        for session_id in sessions:
            expected = dsh_recorded_totals(session_id, args.dsh_home)
            if expected is None:
                failures.append(f"{session_id}: DSH projcache entry not found")
        if len(sessions) == 1 and not failures:
            expected = dsh_recorded_totals(sessions[0], args.dsh_home) or {}
            actual = {
                "uncached_input_tokens": sum(m.input_tokens for m in snapshot.models),
                "cache_read_tokens": sum(m.cache_read_tokens for m in snapshot.models),
                "cache_write_tokens": sum(m.cache_write_tokens for m in snapshot.models),
                "output_tokens": sum(m.output_tokens for m in snapshot.models),
                "total_tokens": snapshot.total_tokens,
            }
            for key in ("uncached_input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "total_tokens"):
                if actual[key] != expected.get(key, -1):
                    failures.append(f"{key}: dashboard={actual[key]} DSH={expected.get(key)}")
        else:
            failures.append("--check-dsh needs exactly one --session with a projcache entry")
        if failures:
            print("DSH check: FAIL — " + "; ".join(failures))
            return 1
        print("DSH check: PASS — session-log totals match DSH's rows.tokenUsage.val.totals")
    if args.json:
        payload = {
            "sessions": snapshot.sessions,
            "missing_sessions": snapshot.missing_sessions,
            "total_tokens": snapshot.total_tokens,
            "total_calls": snapshot.total_calls,
            "total_cost_usd": snapshot.total_cost,
            "unpriced_calls": snapshot.unpriced_calls,
            "unpriced_tokens": snapshot.unpriced_tokens,
            "tokens_per_minute": snapshot.tokens_per_minute,
            "cost_per_hour_usd": snapshot.cost_per_hour,
            "models": [
                {
                    "provider": m.provider,
                    "model": m.model,
                    "calls": m.calls,
                    "input_tokens": m.input_tokens,
                    "cache_read_tokens": m.cache_read_tokens,
                    "cache_write_tokens": m.cache_write_tokens,
                    "output_tokens": m.output_tokens,
                    "total_tokens": m.total_tokens,
                    "cost_usd": m.cost_usd,
                    "unpriced_calls": m.unpriced_calls,
                }
                for m in snapshot.models
            ],
        }
        print(json.dumps(payload, indent=2))
        return 0

    if snapshot.missing_sessions:
        print("missing session logs: " + ", ".join(snapshot.missing_sessions))
    print(f"{'model':<34}{'calls':>6}{'input':>12}{'cache':>12}{'output':>10}{'tokens':>12}{'cost':>12}")
    for model in snapshot.models:
        print(
            f"{model.model:<34}{model.calls:>6}{format_tokens(model.input_tokens):>12}"
            f"{format_tokens(model.cache_read_tokens + model.cache_write_tokens):>12}"
            f"{format_tokens(model.output_tokens):>10}"
            f"{format_tokens(model.total_tokens):>12}"
            f"{format_cost(model.cost_usd, complete=model.priced):>12}"
        )
    print("-" * 98)
    print(
        f"{'TOTAL':<34}{snapshot.total_calls:>6}"
        f"{'':>12}{'':>12}{'':>10}{format_tokens(snapshot.total_tokens):>12}"
        f"{format_cost(snapshot.total_cost, complete=snapshot.cost_complete):>12}"
    )
    if snapshot.unpriced_calls:
        print(f"note: {snapshot.unpriced_calls} call(s) used models without a price and are excluded from cost.")
    print(
        f"rate (last {int(snapshot.window_seconds)}s): {format_rate(snapshot.tokens_per_minute)}"
        f" · projected cost ${snapshot.cost_per_hour:.4f}/hour"
    )
    print(
        "check: total tokens above should equal DSH's rows.tokenUsage.val.totals "
        "(uncachedInputTokens + cacheReadTokens + cacheWriteTokens + outputTokens)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
