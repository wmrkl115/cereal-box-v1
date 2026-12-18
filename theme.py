"""Theme palettes and persisted preference for the Cereal Box station GUI.

The GUI keeps using its module-level palette names (``BG``, ``CARD``,
``TEXT``, ...).  This module owns the two complete palettes, loads/saves the
user's preference, and builds the colour map used to restyle widgets that are
already on screen when the theme changes.

Preference file (JSON)::

    ~/.config/cereal-box/theme.json        (or $XDG_CONFIG_HOME/cereal-box)
    {"theme": "dark"}

Set ``CEREAL_BOX_THEME_FILE`` to use a different file (useful for tests).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, MutableMapping

LIGHT = "light"
DARK = "dark"
DEFAULT_MODE = LIGHT
THEME_FILE_ENV = "CEREAL_BOX_THEME_FILE"

# The light palette is the original Cereal Box palette.  A few extra tokens
# replace colours that used to be hardcoded in cereal_box_gui.py.
LIGHT_PALETTE: dict[str, str] = {
    "BG": "#eef2f8",
    "CARD": "#ffffff",
    "BORDER": "#d6dfec",
    "FIELD": "#f7f9fc",
    "TEXT": "#0f172a",
    "MUTED": "#64748b",
    "ACCENT": "#2563eb",
    "ACCENT_DARK": "#1d4ed8",
    "GREEN": "#15803d",
    "GREEN_BG": "#dcfce7",
    "RED": "#b91c1c",
    "RED_BG": "#fee2e2",
    "AMBER": "#b45309",
    "AMBER_BG": "#fef3c7",
    "BLUE_BG": "#dbeafe",
    "GREY_BG": "#e2e8f0",
    "HEADER_BG": "#1e293b",
    "HEADER_MUTED": "#94a3b8",
    "BUTTON_BG": "#e2e8f0",
    "BUTTON_HOVER": "#cbd5e1",
    "BUTTON_DISABLED": "#94a3b8",
    "DANGER_HOVER": "#991b1b",
    "ON_STATUS": "#f8fafc",
}

# Dark palette: dark surfaces with lighter semantic colours so status text
# still reads clearly.  Values are kept distinct from the light palette where
# the same token changes, which lets us reverse the mapping exactly.
DARK_PALETTE: dict[str, str] = {
    "BG": "#0b1220",
    "CARD": "#111a2e",
    "BORDER": "#263248",
    "FIELD": "#0f172a",
    "TEXT": "#e2e8f0",
    "MUTED": "#94a3b8",
    "ACCENT": "#3b82f6",
    "ACCENT_DARK": "#60a5fa",
    "GREEN": "#4ade80",
    "GREEN_BG": "#12351f",
    "RED": "#f87171",
    "RED_BG": "#3b1616",
    "AMBER": "#fbbf24",
    "AMBER_BG": "#3a2a10",
    "BLUE_BG": "#1e3a5f",
    "GREY_BG": "#1e293b",
    "HEADER_BG": "#020617",
    "HEADER_MUTED": "#a8b6c8",
    "BUTTON_BG": "#1e293b",
    "BUTTON_HOVER": "#334155",
    "BUTTON_DISABLED": "#a8b6c8",
    "DANGER_HOVER": "#dc2626",
    "ON_STATUS": "#101827",
}

PALETTES: dict[str, dict[str, str]] = {LIGHT: LIGHT_PALETTE, DARK: DARK_PALETTE}


# --------------------------------------------------------------------- preference
def preference_path() -> Path:
    """Return the path of the persisted theme preference file."""

    override = os.environ.get(THEME_FILE_ENV)
    if override:
        return Path(override).expanduser()
    config_home = os.environ.get("XDG_CONFIG_HOME")
    base = Path(config_home).expanduser() if config_home else Path.home() / ".config"
    return base / "cereal-box" / "theme.json"


def normalize_mode(mode: Any) -> str:
    """Return a valid mode name, falling back to the default."""

    value = str(mode or "").strip().lower()
    return value if value in PALETTES else DEFAULT_MODE


def load_preference(path: Path | None = None) -> str:
    """Read the saved theme mode; missing or malformed files mean default."""

    target = path or preference_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return DEFAULT_MODE
    if not isinstance(data, dict):
        return DEFAULT_MODE
    return normalize_mode(data.get("theme"))


def save_preference(mode: str, path: Path | None = None) -> bool:
    """Persist *mode* atomically.  Returns True when the file was written."""

    target = path or preference_path()
    payload = json.dumps({"theme": normalize_mode(mode)}, indent=2) + "\n"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".tmp")
        temporary.write_text(payload, encoding="utf-8")
        os.replace(temporary, target)
    except OSError:
        return False
    return True


# ----------------------------------------------------------------------- palettes
def palette(mode: str) -> dict[str, str]:
    """Return a copy of the palette for *mode*."""

    return dict(PALETTES[normalize_mode(mode)])


def other_mode(mode: str) -> str:
    return DARK if normalize_mode(mode) == LIGHT else LIGHT


def apply_to_namespace(namespace: MutableMapping[str, Any], mode: str) -> str:
    """Write the palette constants into a module namespace.

    The GUI calls this with ``globals()`` so every existing reference such as
    ``tk.Label(..., bg=CARD)`` picks up the active theme.
    """

    active = normalize_mode(mode)
    for key, value in PALETTES[active].items():
        namespace[key] = value
    namespace["THEME_MODE"] = active
    return active


def color_map(from_mode: str, to_mode: str | None = None) -> dict[str, str]:
    """Map every colour in *from_mode* to the matching colour in *to_mode*."""

    source = PALETTES[normalize_mode(from_mode)]
    target = PALETTES[normalize_mode(to_mode or other_mode(from_mode))]
    mapping: dict[str, str] = {}
    for key, value in source.items():
        destination = target.get(key)
        if destination is None:
            continue
        # Two source tokens may share a colour (e.g. GREY_BG and BUTTON_BG).
        # They must agree on the destination, otherwise a live restyle would
        # be ambiguous; the palettes above keep such pairs aligned.
        mapping.setdefault(value.lower(), destination.lower())
    return mapping
