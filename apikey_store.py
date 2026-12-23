#!/usr/bin/env python3
"""DeepSeek API-key connection for the Cereal Box station.

DSH stores API keys in ``$DSH_HOME/.credentials.yaml`` (default
``~/.dsh/.credentials.yaml``) under ``refs:`` and prefers a stored key over
environment variables and ``.env`` files.  This module reads status without
exposing the value, writes a key with a minimal line-level edit that preserves
the rest of the user's file, and tests a key against the DeepSeek models
endpoint.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover - pyyaml is present on this host
    yaml = None  # type: ignore[assignment]

try:
    import requests
except ImportError:  # pragma: no cover - requests is required by pipeline.py
    requests = None  # type: ignore[assignment]


REF_NAME = "DEEPSEEK_API_KEY"
MODELS_URL = "https://api.deepseek.com/models"


def dsh_home() -> Path:
    return Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh")).expanduser()


def credentials_path(home: Path | None = None) -> Path:
    return (Path(home) if home is not None else dsh_home()) / ".credentials.yaml"


def ensure_credentials_dir(home: Path | None = None) -> Path:
    """Create the DSH home folder if it does not exist yet."""
    directory = Path(home) if home is not None else dsh_home()
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return directory


def mask_key(value: str) -> str:
    """Return a display-safe preview; never the full secret."""
    value = value.strip()
    if not value:
        return ""
    if len(value) <= 8:
        return "•" * len(value)
    return value[:3] + "•" * (len(value) - 7) + value[-4:]


def validate_api_key(value: str) -> str | None:
    """Return an error message when *value* is not a usable single-line key."""
    raw = value.strip()
    if not raw:
        return "Please enter an API key."
    if "\n" in raw or "\r" in raw:
        return "The API key must be on one line."
    if any(ord(char) < 33 or ord(char) > 126 for char in raw):
        return "The API key must contain only printable ASCII characters without spaces."
    return None


def _parse_credentials(text: str) -> dict[str, Any]:
    if yaml is None:
        raise RuntimeError("PyYAML is required to read ~/.dsh/.credentials.yaml")
    if not text.strip():
        return {}
    data = yaml.safe_load(text)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("credentials file root must be a mapping")
    return data


def read_stored_key(path: Path | None = None) -> str | None:
    path = path or credentials_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    data = _parse_credentials(text)
    refs = data.get("refs")
    if not isinstance(refs, dict):
        return None
    value = refs.get(REF_NAME)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _dotenv_value(path: Path, name: str) -> str | None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    pattern = re.compile(rf"^(?:export\s+)?{re.escape(name)}\s*=\s*(.*)$")
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = pattern.match(stripped)
        if not match:
            continue
        value = match.group(1).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        return value.strip() or None
    return None


def resolve_key(path: Path | None = None, project_dir: Path | None = None) -> tuple[str | None, str]:
    """Return ``(key, source)`` following DSH's stored-first precedence."""
    stored = read_stored_key(path)
    if stored:
        return stored, "stored"
    env_value = os.environ.get(REF_NAME, "").strip()
    if env_value:
        return env_value, "environment"
    home = path.parent if path is not None else dsh_home()
    project = project_dir if project_dir is not None else Path.cwd()
    for candidate, source in (
        (project / ".env", "project .env"),
        (home / ".env", "harness-home .env"),
    ):
        value = _dotenv_value(candidate, REF_NAME)
        if value:
            return value, source
    return None, "none"


def key_status(path: Path | None = None, project_dir: Path | None = None) -> dict[str, Any]:
    path = path or credentials_path()
    ensure_credentials_dir(path.parent)
    key, source = resolve_key(path, project_dir)
    return {
        "configured": bool(key),
        "source": source,
        "masked": mask_key(key or ""),
        "writable": True,
        "path": str(path),
    }


def _find_refs_block(lines: list[str]) -> tuple[int, int] | None:
    start = None
    for index, line in enumerate(lines):
        if re.match(r"^refs\s*:\s*(?:#.*)?$", line.rstrip("\n")):
            start = index
            break
    if start is None:
        return None
    end = len(lines)
    for index in range(start + 1, len(lines)):
        raw = lines[index]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if len(raw) - len(raw.lstrip(" ")) == 0:
            end = index
            break
    return start, end


def _entry_block_end(lines: list[str], key_index: int) -> int:
    raw = lines[key_index]
    base_indent = len(raw) - len(raw.lstrip(" "))
    end = key_index + 1
    while end < len(lines):
        candidate = lines[end]
        stripped = candidate.strip()
        if not stripped:
            end += 1
            continue
        indent = len(candidate) - len(candidate.lstrip(" "))
        if indent <= base_indent:
            break
        end += 1
    return end


def _key_indent(lines: list[str], start: int, end: int) -> str:
    for index in range(start + 1, end):
        line = lines[index]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = line[: len(line) - len(line.lstrip(" "))]
        return indent
    return "  "


def _set_ref_text(text: str, value: str) -> str:
    lines = text.splitlines(keepends=True)
    block = _find_refs_block(lines)
    quoted = json.dumps(value)
    key_pattern = re.compile(rf"^(\s*){re.escape(REF_NAME)}\s*:")
    if block is not None:
        start, end = block
        for index in range(start + 1, end):
            match = key_pattern.match(lines[index])
            if match:
                block_end = min(_entry_block_end(lines, index), end)
                lines[index:block_end] = [f"{match.group(1)}{REF_NAME}: {quoted}\n"]
                return "".join(lines)
        indent = _key_indent(lines, start, end)
        lines.insert(start + 1, f"{indent}{REF_NAME}: {quoted}\n")
        return "".join(lines)
    if text and not text.endswith("\n"):
        text += "\n"
    separator = "\n" if text.strip() else ""
    return text + separator + f"refs:\n  {REF_NAME}: {quoted}\n"


def _remove_ref_text(text: str) -> str:
    lines = text.splitlines(keepends=True)
    block = _find_refs_block(lines)
    if block is None:
        return text
    start, end = block
    key_pattern = re.compile(rf"^\s*{re.escape(REF_NAME)}\s*:")
    for index in range(start + 1, end):
        if key_pattern.match(lines[index]):
            block_end = min(_entry_block_end(lines, index), end)
            del lines[index:block_end]
            # Drop an empty refs: section entirely.
            new_block = _find_refs_block(lines)
            if new_block is not None:
                new_start, new_end = new_block
                has_entry = any(
                    line.strip() and not line.strip().startswith("#")
                    for line in lines[new_start + 1:new_end]
                )
                if not has_entry:
                    del lines[new_start:new_end]
            return "".join(lines)
    return text


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".credentials.", dir=str(path.parent))
    try:
        if hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def save_api_key(value: str, path: Path | None = None) -> Path:
    """Persist *value* under ``refs.DEEPSEEK_API_KEY`` and return the file path."""
    error = validate_api_key(value)
    if error:
        raise ValueError(error)
    path = path or credentials_path()
    try:
        original = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        original = ""
    if not original.strip():
        original = "version: 1\n\n"
    # Refuse to overwrite a file whose YAML the product could not read.
    _parse_credentials(original)
    updated = _set_ref_text(original, value.strip())
    parsed = _parse_credentials(updated)
    if "version" not in parsed:
        updated = "version: 1\n" + updated
        parsed = _parse_credentials(updated)
    refs = parsed.get("refs")
    if not isinstance(refs, dict) or refs.get(REF_NAME) != value.strip():
        raise ValueError("could not update the API key in the credentials file safely")
    _atomic_write(path, updated)
    return path


def remove_api_key(path: Path | None = None) -> bool:
    """Remove the stored key. Return True when a stored key was removed."""
    path = path or credentials_path()
    try:
        original = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    if read_stored_key(path) is None:
        return False
    updated = _remove_ref_text(original)
    _atomic_write(path, updated)
    return True


def test_api_key(value: str, timeout: float = 15.0) -> dict[str, Any]:
    """Check *value* against the DeepSeek models endpoint without leaking it."""
    error = validate_api_key(value)
    if error:
        return {"ok": False, "status_code": None, "message": error, "models": []}
    if requests is None:
        return {"ok": False, "status_code": None, "message": "The requests package is not available.", "models": []}
    url = os.environ.get("DEEPSEEK_MODELS_URL", MODELS_URL)
    try:
        response = requests.get(
            url,
            headers={"x-api-key": value.strip(), "User-Agent": "cereal-box-station/1.0"},
            timeout=timeout,
            allow_redirects=False,
        )
    except Exception as exc:  # network failures are reported, not raised
        return {
            "ok": False,
            "status_code": None,
            "message": f"Could not reach DeepSeek: {type(exc).__name__}: {exc}",
            "models": [],
        }
    if response.status_code == 200:
        models: list[str] = []
        try:
            payload = response.json()
            for item in payload.get("data", []) if isinstance(payload, dict) else []:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    models.append(item["id"])
        except ValueError:
            pass
        listed = ", ".join(models[:8]) + ("…" if len(models) > 8 else "")
        message = f"Connected — {len(models)} model(s) available"
        if listed:
            message += f": {listed}"
        return {"ok": True, "status_code": 200, "message": message, "models": models}
    if response.status_code in {401, 403}:
        return {
            "ok": False,
            "status_code": response.status_code,
            "message": f"DeepSeek rejected the API key (HTTP {response.status_code}).",
            "models": [],
        }
    return {
        "ok": False,
        "status_code": response.status_code,
        "message": f"DeepSeek answered with HTTP {response.status_code}.",
        "models": [],
    }


if __name__ == "__main__":  # small manual helper: never prints the key itself
    status = key_status()
    print(f"credentials file: {status['path']}")
    print(f"configured: {status['configured']} source={status['source']} preview={status['masked']}")
