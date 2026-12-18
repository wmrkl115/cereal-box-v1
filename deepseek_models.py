#!/usr/bin/env python3
"""DeepSeek model choices shared by the Cereal Box GUI and pipeline.

Cereal Box talks to DeepSeek through DeepSeek Harness (DSH) sessions.  DSH
registers its API-key route as the ``deepseek-official`` provider; the catalog
shipped with DSH 0.3.0-rc.2 exposes ``deepseek-flash`` and
``deepseek-v4-pro``.  The GUI offers these ids, ``init.py`` forwards the pick
to ``pipeline.py``, and ``pipeline.py`` applies it with DSH's
``session/selectModel`` RPC before the Manager/worker prompts run.

Keep :data:`MODEL_CHOICES` in sync with ``models/catalog`` on the running DSH
profile if DeepSeek publishes another model under a new id.

Cereal Box is an independent project and is not affiliated with DeepSeek.
"""

from __future__ import annotations

from dataclasses import dataclass

#: DSH provider for the DeepSeek API-key route configured by the API key dialog.
PROVIDER = "deepseek-official"
#: Human-readable provider name shown in the GUI.
PROVIDER_LABEL = "DeepSeek API"

#: Empty id means "do not call selectModel; leave the DSH profile default alone".
DEFAULT_CHOICE = ""


@dataclass(frozen=True)
class ModelChoice:
    """One selectable DeepSeek model."""

    id: str
    label: str
    summary: str


#: Models exposed by the DeepSeek provider catalog in DSH 0.3.0-rc.2.
MODEL_CHOICES: tuple[ModelChoice, ...] = (
    ModelChoice(
        id="deepseek-flash",
        label="DeepSeek-V4.1-Flash",
        summary="fast, everyday",
    ),
    ModelChoice(
        id="deepseek-v4-pro",
        label="DeepSeek-V4-Pro",
        summary="stronger reasoning",
    ),
)

MODEL_IDS: tuple[str, ...] = tuple(choice.id for choice in MODEL_CHOICES)

#: Dropdown text for "leave DSH's configured default in place".
DEFAULT_LABEL = "DSH default (no override)"

#: (model id, combobox label) pairs; ids are empty for the DSH default entry.
SELECTOR_OPTIONS: tuple[tuple[str, str], ...] = (
    (DEFAULT_CHOICE, DEFAULT_LABEL),
    *(
        (choice.id, f"{choice.label} — {choice.summary}")
        for choice in MODEL_CHOICES
    ),
)

DISPLAY_BY_ID: dict[str, str] = dict(SELECTOR_OPTIONS)
ID_BY_DISPLAY: dict[str, str] = {display: model_id for model_id, display in SELECTOR_OPTIONS}


def find(model_id: str) -> ModelChoice | None:
    """Return the choice for *model_id*, or ``None`` when it is not offered."""
    for choice in MODEL_CHOICES:
        if choice.id == model_id:
            return choice
    return None


def display_for(model_id: str) -> str:
    """Return the combobox label for *model_id* (unknown ids use the default)."""
    return DISPLAY_BY_ID.get(model_id, DEFAULT_LABEL)


def id_for_display(display: str) -> str:
    """Return the model id selected by *display* (unknown labels use the default)."""
    return ID_BY_DISPLAY.get(display, DEFAULT_CHOICE)


def label_for(model_id: str) -> str:
    """Return the short model name used in logs and summaries."""
    choice = find(model_id)
    return choice.label if choice is not None else "DSH default"


def selector_labels() -> tuple[str, ...]:
    """Return the combobox labels in display order."""
    return tuple(display for _, display in SELECTOR_OPTIONS)
