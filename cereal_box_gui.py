#!/usr/bin/env python3
"""Cereal Box one-station GUI.

A single window that owns the whole Manager pipeline:
  * prompt input and run/stop controls
  * live workflow view (Manager phase, plan, per-worker status, actions)
  * Manager live progress reports during the worker phase
  * dashboard metrics (phase, elapsed time, agents, failures, Manager thread)
  * the final Manager briefing
  * results-folder links, result files, and recent result folders
  * DeepSeek API-key connection (status, save, test)
"""

from __future__ import annotations

import argparse
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import apikey_store
import apikey_store
import deepseek_models
import theme
import usage_metrics
from cereal_events import parse_event_line
from station_state import StationState


# --------------------------------------------------------------------------
# Palette / fonts
# --------------------------------------------------------------------------
# Colour names (BG, CARD, TEXT, ...) are filled in from theme.py so the whole
# UI can switch between light and dark at runtime.  The rest of this file keeps
# referring to the same palette names as before.
theme.apply_to_namespace(globals(), theme.DEFAULT_MODE)

F_TITLE = ("DejaVu Sans", 17, "bold")
F_BOLD = ("DejaVu Sans", 10, "bold")
F_BODY = ("DejaVu Sans", 10)
F_SMALL = ("DejaVu Sans", 8)
F_MONO = ("DejaVu Sans Mono", 9)
F_METRIC = ("DejaVu Sans", 14, "bold")

ASSETS_DIR = Path(__file__).resolve().parent / "assets"


def _init_command(init_script: Path) -> list[str]:
    """Return the command that starts init.py, including in a frozen build."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--internal-init"]
    return [sys.executable, "-u", str(init_script)]


def _status_colors() -> dict[str, tuple[str, str]]:
    return {
        "pending": (MUTED, GREY_BG),
        "starting": (ACCENT_DARK, BLUE_BG),
        "running": (ACCENT_DARK, BLUE_BG),
        "reporting": (ACCENT_DARK, BLUE_BG),
        "triaging": (ACCENT_DARK, BLUE_BG),
        "plan ready": (GREEN, GREEN_BG),
        "briefing": (ACCENT_DARK, BLUE_BG),
        "completed": (GREEN, GREEN_BG),
        "ready": (GREEN, GREEN_BG),
        "failed": (RED, RED_BG),
        "timeout": (RED, RED_BG),
        "stopped": (RED, RED_BG),
        "done": (GREEN, GREEN_BG),
        "closed": (MUTED, GREY_BG),
    }


STATUS_COLORS = _status_colors()


def _activate_palette(mode: str) -> str:
    """Switch the module palette and derived status colours to *mode*."""

    global STATUS_COLORS

    active = theme.apply_to_namespace(globals(), mode)
    STATUS_COLORS = _status_colors()
    return active


def open_with_desktop(path: Path) -> None:
    """Open a folder/file with the user's desktop handler."""
    try:
        if sys.platform.startswith("darwin"):
            subprocess.Popen(["open", str(path)])
        elif os.name == "nt":  # pragma: no cover - not used on this host
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(
                ["xdg-open", str(path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except Exception as exc:  # pragma: no cover - UI error path
        messagebox.showerror("Cereal Box", f"Could not open {path}: {exc}")


class ApiKeyDialog(tk.Toplevel):
    """Small dialog for inspecting, saving and testing the DeepSeek API key."""

    def __init__(self, parent: "CerealBoxStation") -> None:
        super().__init__(parent.root)
        self.parent = parent
        self.title("DeepSeek API key")
        self.configure(bg=CARD)
        self.resizable(False, False)
        self.transient(parent.root)
        self._build()
        self.refresh_status()
        try:
            self.grab_set()
        except tk.TclError:
            pass
        self.entry.focus_set()

    def _build(self) -> None:
        outer = tk.Frame(self, bg=CARD, padx=16, pady=14)
        outer.pack(fill="both", expand=True)
        tk.Label(
            outer,
            text="DeepSeek API key connection",
            bg=CARD,
            fg=TEXT,
            font=F_BOLD,
        ).pack(anchor="w")
        tk.Label(
            outer,
            text="DSH stores the key in ~/.dsh/.credentials.yaml (owner-only). "
            "A stored key takes effect for the next Manager/worker request.",
            bg=CARD,
            fg=MUTED,
            font=F_SMALL,
            wraplength=470,
            justify="left",
        ).pack(anchor="w", pady=(2, 10))
        self.status_label = tk.Label(
            outer, text="", bg=outer["bg"], fg=TEXT, font=F_BODY, justify="left", anchor="w"
        )
        self.status_label.pack(fill="x")
        self.path_label = tk.Label(
            outer, text="", bg=outer["bg"], fg=MUTED, font=F_SMALL, anchor="w"
        )
        self.path_label.pack(fill="x", pady=(2, 8))
        row = tk.Frame(outer, bg=CARD)
        row.pack(fill="x")
        tk.Label(row, text="New key:", bg=CARD, fg=TEXT, font=F_BODY).pack(side="left")
        self.key_var = tk.StringVar()
        self.entry = tk.Entry(
            row,
            textvariable=self.key_var,
            show="•",
            width=36,
            font=F_MONO,
            relief="flat",
            bg=FIELD,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
        )
        self.entry.pack(side="left", padx=(8, 8), ipady=4, fill="x", expand=True)
        self.show_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            row,
            text="Show",
            variable=self.show_var,
            command=self._toggle_show,
            bg=CARD,
            activebackground=CARD,
            selectcolor=CARD,
            fg=MUTED,
            font=F_SMALL,
        ).pack(side="left")
        buttons = tk.Frame(outer, bg=CARD)
        buttons.pack(fill="x", pady=(10, 0))
        self.save_button = self._button(buttons, "Save key", self.save, primary=True)
        self.save_button.pack(side="left")
        self.test_button = self._button(buttons, "Test connection", self.test)
        self.test_button.pack(side="left", padx=(8, 0))
        self.remove_button = self._button(buttons, "Remove stored key", self.remove)
        self.remove_button.pack(side="left", padx=(8, 0))
        self._button(buttons, "Close", self.destroy).pack(side="right")
        self.result_label = tk.Label(
            outer, text="", bg=outer["bg"], fg=MUTED, font=F_BODY, wraplength=470, justify="left"
        )
        self.result_label.pack(fill="x", pady=(10, 0))
        tk.Label(
            outer,
            text=(
                "Cereal Box is an independent project and is not affiliated with DeepSeek. "
                "The key is used only for requests sent to DeepSeek's API."
            ),
            bg=outer["bg"],
            fg=MUTED,
            font=F_SMALL,
            wraplength=470,
            justify="left",
        ).pack(fill="x", pady=(10, 0))

    def _button(self, parent: tk.Widget, text: str, command: Any, primary: bool = False) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            command=command,
            bg=ACCENT if primary else BUTTON_BG,
            fg=ON_STATUS if primary else TEXT,
            activebackground=ACCENT_DARK if primary else BUTTON_HOVER,
            activeforeground=ON_STATUS if primary else TEXT,
            disabledforeground=BUTTON_DISABLED,
            relief="flat",
            padx=12,
            pady=5,
            font=F_BODY,
            cursor="hand2",
        )

    def _toggle_show(self) -> None:
        self.entry.configure(show="" if self.show_var.get() else "•")

    def refresh_status(self) -> None:
        status = apikey_store.key_status()
        if status["configured"]:
            self.status_label.configure(
                text=f"Configured — source: {status['source']} — preview: {status['masked']}",
                fg=GREEN,
            )
        else:
            self.status_label.configure(
                text="Not configured — the Manager and workers cannot call DeepSeek until a key is saved.",
                fg=RED,
            )
        self.path_label.configure(text=f"Credentials file: {status['path']}")

    def save(self) -> None:
        value = self.key_var.get().strip()
        try:
            path = apikey_store.save_api_key(value)
        except Exception as exc:
            self.result_label.configure(text=f"Could not save: {exc}", fg=RED)
            return
        self.key_var.set("")
        self.refresh_status()
        self.result_label.configure(text=f"Saved to {path}. It applies to the next request.", fg=GREEN)
        self.parent.refresh_api_status()

    def remove(self) -> None:
        if not messagebox.askyesno(
            "Remove API key",
            "Remove the stored DEEPSEEK_API_KEY from the credentials file?",
            parent=self,
        ):
            return
        removed = apikey_store.remove_api_key()
        self.key_var.set("")
        self.refresh_status()
        self.result_label.configure(
            text="Stored key removed." if removed else "No stored key was present.",
            fg=MUTED,
        )
        self.parent.refresh_api_status()

    def test(self) -> None:
        value = self.key_var.get().strip()
        if not value:
            value, source = apikey_store.resolve_key()
            if not value:
                self.result_label.configure(text="No key is configured to test.", fg=RED)
                return
            source_note = f" (testing {source} key)"
        else:
            source_note = ""
        self.test_button.configure(state="disabled")
        self.result_label.configure(text=f"Testing connection{source_note}…", fg=MUTED)

        def worker() -> None:
            result = apikey_store.test_api_key(value)
            self.after(0, lambda: self._show_test_result(result))

        threading.Thread(target=worker, daemon=True).start()

    def _show_test_result(self, result: dict[str, Any]) -> None:
        self.test_button.configure(state="normal")
        color = GREEN if result.get("ok") else RED
        self.result_label.configure(text=str(result.get("message", "")), fg=color)


class CerealBoxStation:
    def __init__(self, workspace_root: Path, init_script: Path) -> None:
        self.workspace_root = workspace_root.expanduser().resolve()
        self.init_script = init_script.expanduser().resolve()
        self.state = StationState(self.workspace_root)
        self.process: subprocess.Popen[str] | None = None
        self.request_file: Path | None = None
        self.messages: "queue.Queue[tuple[str, Any]]" = queue.Queue()
        self.user_stopped = False
        self.reports_shown = 0
        self.briefing_shown = ""
        self.results_scanned_for = ""
        self.worker_widgets: dict[str, dict[str, Any]] = {}
        self.worker_cards: dict[str, tk.Frame] = {}
        self.log_lines: list[str] = []
        self.log_window: tk.Toplevel | None = None
        self.log_text: tk.Text | None = None
        self.api_dialog: ApiKeyDialog | None = None
        self.step_labels: dict[str, tk.Label] = {}
        # Load the saved light/dark preference before the first widget is
        # built so the window opens directly in the right palette.
        self.theme_mode = theme.load_preference()
        _activate_palette(self.theme_mode)
        self.theme_button: tk.Button | None = None
        self.usage_tracker = usage_metrics.UsageTracker()
        self._usage_last_refresh = 0.0
        self.usage_tree: ttk.Treeview | None = None
        self.usage_metric_labels: dict[str, tk.Label] = {}
        self.summary_process: subprocess.Popen[str] | None = None
        self.summary_busy = False
        self.summary_path: Path | None = None
        self.deepseek_logo: tk.PhotoImage | None = None

        self.root = tk.Tk()
        self.root.title("Cereal Box — One-Station Console")
        self.root.geometry("1320x880")
        self.root.minsize(1120, 720)
        self.root.configure(bg=BG)
        self._build()
        self._apply_theme(self.theme_mode, recolor_from=None, persist=False)
        self.refresh_api_status()
        self.refresh_recent_results()
        self.refresh_all()
        self.root.after(100, self.drain_queue)
        self.root.after(250, self.tick)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ------------------------------------------------------------------ build
    def _build(self) -> None:
        self._build_header()
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True)
        self.station_page = tk.Frame(self.notebook, bg=BG)
        self.summary_page = tk.Frame(self.notebook, bg=BG)
        self.notebook.add(self.station_page, text="Station")
        self.notebook.add(self.summary_page, text="Work summary")
        self._build_disclaimer_footer()
        content = tk.Frame(self.station_page, bg=BG)
        content.pack(fill="both", expand=True, padx=12, pady=10)
        content.grid_columnconfigure(0, weight=58, uniform="cols")
        content.grid_columnconfigure(1, weight=42, uniform="cols")
        content.grid_rowconfigure(0, weight=1)

        left = tk.Frame(content, bg=BG)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        right = tk.Frame(content, bg=BG)
        right.grid(row=0, column=1, sticky="nsew", padx=(6, 0))

        left.grid_columnconfigure(0, weight=1)
        left.grid_rowconfigure(1, weight=1)
        left.grid_rowconfigure(2, weight=1)
        self._build_request_card(left).grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self._build_workflow_card(left).grid(row=1, column=0, sticky="nsew", pady=(0, 8))
        self._build_results_card(left).grid(row=2, column=0, sticky="nsew")

        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(1, weight=1)
        right.grid_rowconfigure(2, weight=1)
        self._build_dashboard_card(right).grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self._build_manager_card(right).grid(row=1, column=0, sticky="nsew", pady=(0, 8))
        self._build_briefing_card(right).grid(row=2, column=0, sticky="nsew")
        self._build_summary_page(self.summary_page)

    # ------------------------------------------------------------------ theme
    # Colour options that may hold a palette colour on already-created widgets.
    _COLOR_OPTIONS = (
        "background",
        "foreground",
        "activebackground",
        "activeforeground",
        "selectcolor",
        "selectbackground",
        "selectforeground",
        "highlightbackground",
        "highlightcolor",
        "disabledforeground",
        "insertbackground",
        "troughcolor",
    )
    def _theme_button_label(self) -> str:
        return "Switch to light" if self.theme_mode == theme.DARK else "Switch to dark"

    def toggle_theme(self) -> None:
        """Switch between light and dark, restyle the live UI and persist it."""

        target = theme.other_mode(self.theme_mode)
        self._apply_theme(target, recolor_from=self.theme_mode, persist=True)

    def _apply_theme(
        self,
        mode: str,
        *,
        recolor_from: str | None = None,
        persist: bool = False,
    ) -> None:
        """Activate *mode* on the palette globals and all existing widgets."""

        if recolor_from and recolor_from != mode:
            self._recolor_tree(self.root, theme.color_map(recolor_from, mode))
        self.theme_mode = _activate_palette(mode)
        # Defaults for widgets created later (worker cards, dialogs, raw log).
        self._apply_option_defaults()
        self._style_native_widgets(self.root)
        self._apply_ttk_theme(self.theme_mode == theme.DARK)
        if self.theme_button is not None:
            try:
                self.theme_button.configure(text=self._theme_button_label())
            except tk.TclError:
                pass
        if persist:
            theme.save_preference(self.theme_mode)

    def _recolor_tree(self, widget: tk.Widget, mapping: dict[str, str]) -> None:
        """Recolour *widget* and its descendants using a light/dark colour map."""

        if not mapping:
            return
        try:
            for option in self._COLOR_OPTIONS:
                try:
                    current = widget.cget(option)
                except tk.TclError:
                    continue
                replacement = mapping.get(str(current).strip().lower())
                if replacement and replacement != str(current).strip().lower():
                    try:
                        widget.configure(**{option: replacement})
                    except tk.TclError:
                        pass
            if isinstance(widget, tk.Text):
                for tag in widget.tag_names():
                    for option in ("foreground", "background"):
                        try:
                            current = widget.tag_cget(tag, option)
                        except tk.TclError:
                            continue
                        replacement = mapping.get(str(current).strip().lower())
                        if replacement and replacement != str(current).strip().lower():
                            try:
                                widget.tag_configure(tag, **{option: replacement})
                            except tk.TclError:
                                pass
            elif isinstance(widget, tk.Canvas):
                for item in widget.find_all():
                    try:
                        current = widget.itemcget(item, "fill")
                    except tk.TclError:
                        continue
                    replacement = mapping.get(str(current).strip().lower())
                    if replacement and replacement != str(current).strip().lower():
                        try:
                            widget.itemconfigure(item, fill=replacement)
                        except tk.TclError:
                            pass
        except tk.TclError:
            return
        for child in widget.winfo_children():
            self._recolor_tree(child, mapping)

    def _style_native_widgets(self, widget: tk.Widget) -> None:
        """Keep text cursors and selections readable in the active theme."""

        try:
            if isinstance(widget, (tk.Text, tk.Entry, tk.Spinbox)):
                widget.configure(
                    insertbackground=TEXT,
                    selectbackground=BLUE_BG,
                    selectforeground=TEXT,
                )
            elif isinstance(widget, tk.Listbox):
                widget.configure(selectbackground=BLUE_BG, selectforeground=TEXT)
        except tk.TclError:
            pass
        for child in widget.winfo_children():
            self._style_native_widgets(child)

    def _apply_option_defaults(self) -> None:
        """Apply defaults so widgets created after a switch use the new theme."""

        options = {
            "*Text.insertBackground": TEXT,
            "*Text.selectBackground": BLUE_BG,
            "*Text.selectForeground": TEXT,
            "*Entry.insertBackground": TEXT,
            "*Entry.selectBackground": BLUE_BG,
            "*Entry.selectForeground": TEXT,
            "*Spinbox.insertBackground": TEXT,
            "*Spinbox.selectBackground": BLUE_BG,
            "*Spinbox.selectForeground": TEXT,
            "*TCombobox*Listbox.background": FIELD,
            "*TCombobox*Listbox.foreground": TEXT,
            "*TCombobox*Listbox.selectBackground": BLUE_BG,
            "*TCombobox*Listbox.selectForeground": TEXT,
        }
        for pattern, value in options.items():
            self.root.option_add(pattern, value)

    def _apply_ttk_theme(self, dark: bool) -> None:
        """Restyle ttk widgets with dedicated dark styles; light uses defaults.

        The built-in light styles are never modified.  Dark mode uses styles
        with a ``CerealDark.`` prefix, and switching back just restores the
        stock style name on each widget, so light mode stays exactly as it was.
        """

        style = ttk.Style(self.root)
        if dark:
            self._configure_dark_ttk_styles(style)
        for widget in self._iter_widgets(self.root):
            try:
                widget_class = widget.winfo_class()
                if widget_class == "TScrollbar":
                    orient = str(widget.cget("orient")).capitalize()
                    style_name = (
                        f"CerealDark.{orient}.TScrollbar"
                        if dark
                        else f"{orient}.TScrollbar"
                    )
                elif widget_class == "TCombobox":
                    style_name = "CerealDark.TCombobox" if dark else "TCombobox"
                elif widget_class == "TProgressbar":
                    orient = str(widget.cget("orient")).capitalize()
                    style_name = (
                        f"CerealDark.{orient}.TProgressbar"
                        if dark
                        else f"{orient}.TProgressbar"
                    )
                else:
                    continue
                widget.configure(style=style_name)
            except tk.TclError:
                pass

    def _iter_widgets(self, widget: tk.Widget):
        yield widget
        for child in widget.winfo_children():
            yield from self._iter_widgets(child)

    def _configure_dark_ttk_styles(self, style: ttk.Style) -> None:
        """Create the ``CerealDark.*`` styles from the active palette."""

        for orient in ("Vertical", "Horizontal"):
            base = f"{orient}.TScrollbar"
            custom = f"CerealDark.{orient}.TScrollbar"
            try:
                style.layout(custom, style.layout(base))
            except tk.TclError:
                continue
            style.configure(
                custom,
                background=BUTTON_BG,
                troughcolor=FIELD,
                arrowcolor=MUTED,
                bordercolor=BORDER,
                lightcolor=CARD,
                darkcolor=BG,
            )
            style.map(
                custom,
                background=[
                    ("disabled", BUTTON_HOVER),
                    ("active", BUTTON_HOVER),
                    ("pressed", BUTTON_HOVER),
                    ("!disabled", BUTTON_BG),
                ],
                troughcolor=[("!disabled", FIELD)],
                arrowcolor=[("disabled", MUTED), ("!disabled", MUTED)],
            )
            base = f"{orient}.TProgressbar"
            custom = f"CerealDark.{orient}.TProgressbar"
            try:
                style.layout(custom, style.layout(base))
            except tk.TclError:
                continue
            style.configure(
                custom,
                background=ACCENT,
                troughcolor=GREY_BG,
                bordercolor=BORDER,
                lightcolor=ACCENT_DARK,
                darkcolor=ACCENT_DARK,
            )
        try:
            style.layout("CerealDark.TCombobox", style.layout("TCombobox"))
        except tk.TclError:
            return
        style.configure(
            "CerealDark.TCombobox",
            fieldbackground=FIELD,
            background=BUTTON_BG,
            foreground=TEXT,
            arrowcolor=TEXT,
            selectbackground=BLUE_BG,
            selectforeground=TEXT,
            bordercolor=BORDER,
            lightcolor=CARD,
            darkcolor=CARD,
        )
        style.map(
            "CerealDark.TCombobox",
            fieldbackground=[("readonly", FIELD), ("disabled", FIELD)],
            foreground=[
                ("readonly", TEXT),
                ("readonly", "focus", TEXT),
                ("disabled", MUTED),
            ],
            background=[("active", BUTTON_HOVER), ("pressed", BUTTON_HOVER)],
            selectbackground=[("readonly", BLUE_BG)],
            selectforeground=[("readonly", TEXT)],
            arrowcolor=[("disabled", MUTED)],
        )

    def _card(self, parent: tk.Widget, title: str, subtitle: str = "") -> tuple[tk.Frame, tk.Frame, tk.Frame]:
        card = tk.Frame(parent, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        header = tk.Frame(card, bg=CARD)
        header.pack(fill="x", padx=12, pady=(9, 2))
        tk.Label(header, text=title, bg=CARD, fg=TEXT, font=F_BOLD).pack(side="left")
        if subtitle:
            tk.Label(header, text=subtitle, bg=CARD, fg=MUTED, font=F_SMALL).pack(
                side="left", padx=(8, 0), pady=(2, 0)
            )
        body = tk.Frame(card, bg=CARD)
        body.pack(fill="both", expand=True, padx=12, pady=(4, 10))
        return card, body, header

    def _button(
        self,
        parent: tk.Widget,
        text: str,
        command: Any,
        *,
        primary: bool = False,
        danger: bool = False,
        small: bool = False,
    ) -> tk.Button:
        if primary:
            bg, fg, active = ACCENT, ON_STATUS, ACCENT_DARK
        elif danger:
            bg, fg, active = RED, ON_STATUS, DANGER_HOVER
        else:
            bg, fg, active = BUTTON_BG, TEXT, BUTTON_HOVER
        button = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=active,
            activeforeground=fg,
            disabledforeground=BUTTON_DISABLED,
            relief="flat",
            padx=8 if small else 14,
            pady=3 if small else 6,
            font=F_SMALL if small else F_BODY,
            cursor="hand2",
        )
        return button

    def _build_header(self) -> None:
        header = tk.Frame(self.root, bg=HEADER_BG)
        header.pack(fill="x")
        left = tk.Frame(header, bg=HEADER_BG)
        left.pack(side="left", padx=16, pady=10)
        tk.Label(left, text="Cereal Box", bg=HEADER_BG, fg="white", font=F_TITLE).pack(side="left")
        try:
            self.deepseek_logo = tk.PhotoImage(file=str(ASSETS_DIR / "deepseek-logo.png"))
            tk.Label(left, image=self.deepseek_logo, bg=HEADER_BG, bd=0).pack(
                side="left", padx=(12, 0), pady=(3, 0)
            )
        except tk.TclError:
            tk.Label(
                left,
                text="DeepSeek",
                bg=HEADER_BG,
                fg="#93c5fd",
                font=F_SMALL,
            ).pack(side="left", padx=(12, 0), pady=(6, 0))
        tk.Label(
            left,
            text="  Cereal Box · one-station console",
            bg=HEADER_BG,
            fg=HEADER_MUTED,
            font=F_BODY,
        ).pack(side="left", pady=(6, 0))

        right = tk.Frame(header, bg=HEADER_BG)
        right.pack(side="right", padx=14, pady=10)
        self.api_button = self._button(right, "API key: …", self.open_api_dialog, small=True)
        self.api_button.pack(side="right", padx=(6, 0))
        self.raw_log_button = self._button(right, "Raw log", self.show_raw_log, small=True)
        self.raw_log_button.pack(side="right", padx=(6, 0))
        self.header_results_button = self._button(
            right, "Open results", self.open_results_folder, small=True
        )
        self.header_results_button.pack(side="right")
        self.theme_button = self._button(
            right, self._theme_button_label(), self.toggle_theme, small=True
        )
        self.theme_button.pack(side="right", padx=(0, 6))

    def _build_disclaimer_footer(self) -> None:
        footer = tk.Frame(self.root, bg=GREY_BG)
        footer.pack(side="bottom", fill="x")
        tk.Label(
            footer,
            text=(
                "Cereal Box is an independent project and is not affiliated with DeepSeek. "
                "DeepSeek and the DeepSeek logo are trademarks of DeepSeek."
            ),
            bg=GREY_BG,
            fg="#475569",
            font=F_SMALL,
            anchor="w",
        ).pack(fill="x", padx=14, pady=5)

    def _build_request_card(self, parent: tk.Widget) -> tk.Frame:
        card, body, _ = self._card(parent, "Request", "what should the Manager plan and run?")
        self.request_text = tk.Text(
            body,
            height=4,
            wrap="word",
            font=F_BODY,
            bg=FIELD,
            fg=TEXT,
            relief="flat",
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
            padx=8,
            pady=6,
        )
        self.request_text.pack(fill="x")
        self.request_text.bind("<Control-Return>", lambda _e: (self.start_run(), "break")[1])

        controls = tk.Frame(body, bg=CARD)
        controls.pack(fill="x", pady=(8, 0))
        self.run_button = self._button(controls, "Run", self.start_run, primary=True)
        self.run_button.pack(side="left")
        self.stop_button = self._button(controls, "Stop", self.stop_run, danger=True)
        self.stop_button.pack(side="left", padx=(8, 0))
        self.stop_button.configure(state="disabled")

        self.reuse_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            controls,
            text="Reuse previous Manager thread",
            variable=self.reuse_var,
            bg=CARD,
            activebackground=CARD,
            selectcolor=CARD,
            highlightthickness=0,
            fg=TEXT,
            font=F_SMALL,
        ).pack(side="left", padx=(12, 0))

        self.browser_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            controls,
            text="Open DSH browser windows",
            variable=self.browser_var,
            bg=CARD,
            activebackground=CARD,
            selectcolor=CARD,
            highlightthickness=0,
            fg=TEXT,
            font=F_SMALL,
        ).pack(side="left", padx=(10, 0))

        self.confirm_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            controls,
            text="Confirm mode",
            variable=self.confirm_var,
            bg=CARD,
            activebackground=CARD,
            selectcolor=CARD,
            highlightthickness=0,
            fg=TEXT,
            font=F_SMALL,
        ).pack(side="left", padx=(10, 0))

        model_row = tk.Frame(body, bg=CARD)
        model_row.pack(fill="x", pady=(8, 0))
        tk.Label(
            model_row,
            text="DeepSeek model (Manager + workers):",
            bg=CARD,
            fg=TEXT,
            font=F_SMALL,
        ).pack(side="left")
        self.model_var = tk.StringVar(value=deepseek_models.DEFAULT_LABEL)
        self.model_combo = ttk.Combobox(
            model_row,
            textvariable=self.model_var,
            values=deepseek_models.selector_labels(),
            state="readonly",
            width=40,
            font=F_SMALL,
        )
        self.model_combo.pack(side="left", padx=(6, 0))
        self.model_combo.bind("<<ComboboxSelected>>", self._on_model_selected)
        self.model_note = tk.Label(
            body,
            text="",
            bg=CARD,
            fg=MUTED,
            font=F_SMALL,
            anchor="w",
            justify="left",
            wraplength=650,
        )
        self.model_note.pack(fill="x", pady=(2, 0))
        self._on_model_selected()

        options = tk.Frame(body, bg=CARD)
        options.pack(fill="x", pady=(6, 0))
        tk.Label(options, text="Manager updates every", bg=CARD, fg=MUTED, font=F_SMALL).pack(side="left")
        self.interval_var = tk.StringVar(value="25")
        spin = tk.Spinbox(
            options,
            from_=0,
            to=600,
            increment=5,
            width=5,
            textvariable=self.interval_var,
            font=F_SMALL,
            relief="flat",
            bg=FIELD,
            fg=TEXT,
            highlightthickness=1,
            highlightbackground=BORDER,
        )
        spin.pack(side="left", padx=(4, 3))
        tk.Label(options, text="seconds (0 = off)", bg=CARD, fg=MUTED, font=F_SMALL).pack(side="left")

        tk.Label(options, text="Workspace:", bg=CARD, fg=MUTED, font=F_SMALL).pack(
            side="left", padx=(14, 3)
        )
        self.workspace_label = tk.Label(
            options,
            text=str(self.workspace_root),
            bg=CARD,
            fg=TEXT,
            font=F_SMALL,
            anchor="w",
        )
        self.workspace_label.pack(side="left", fill="x", expand=True)
        self._button(options, "Change…", self.choose_workspace, small=True).pack(side="left")

        guards = tk.Frame(body, bg=CARD)
        guards.pack(fill="x", pady=(6, 0))

        def guard_spin(label: str, variable: tk.StringVar, low: int, high: int) -> None:
            tk.Label(guards, text=label, bg=CARD, fg=MUTED, font=F_SMALL).pack(side="left")
            tk.Spinbox(
                guards,
                from_=low,
                to=high,
                increment=1,
                width=4,
                textvariable=variable,
                font=F_SMALL,
                relief="flat",
                bg=FIELD,
                fg=TEXT,
                highlightthickness=1,
                highlightbackground=BORDER,
            ).pack(side="left", padx=(3, 8))

        self.parallel_var = tk.StringVar(value="3")
        guard_spin("Parallel workers", self.parallel_var, 1, 8)
        self.max_actions_var = tk.StringVar(value="60")
        guard_spin("Tool actions", self.max_actions_var, 5, 200)
        self.max_images_var = tk.StringVar(value="3")
        guard_spin("Images", self.max_images_var, 0, 10)
        self.max_searches_var = tk.StringVar(value="8")
        guard_spin("Web searches", self.max_searches_var, 0, 30)
        self.max_fetches_var = tk.StringVar(value="6")
        guard_spin("Fetches", self.max_fetches_var, 0, 30)
        self.max_builds_var = tk.StringVar(value="4")
        guard_spin("Chart/table builds", self.max_builds_var, 0, 20)

        tk.Label(
            guards,
            text="Runner stops a worker at these limits; 1 parallel worker = serial.",
            bg=CARD,
            fg=MUTED,
            font=F_SMALL,
        ).pack(side="left")

        budget_row = tk.Frame(body, bg=CARD)
        budget_row.pack(fill="x", pady=(10, 0))
        tk.Label(
            budget_row,
            text="Total Budget Control",
            bg=CARD,
            fg=TEXT,
            font=F_BOLD,
        ).grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.total_budget_var = tk.StringVar(value="5")
        self.total_budget_spin = tk.Spinbox(
            budget_row,
            from_=1,
            to=100000,
            increment=1,
            width=8,
            textvariable=self.total_budget_var,
            font=F_BOLD,
            relief="flat",
            bg=FIELD,
            fg=TEXT,
            highlightthickness=1,
            highlightbackground=BORDER,
        )
        self.total_budget_spin.grid(row=0, column=1, padx=(0, 6))
        self.budget_mode_var = tk.StringVar(value="Limit cost")
        self.budget_mode_combo = ttk.Combobox(
            budget_row,
            textvariable=self.budget_mode_var,
            values=("Limit cost", "Limit tokens"),
            state="readonly",
            width=14,
            font=F_SMALL,
        )
        self.budget_mode_combo.grid(row=0, column=2, padx=(0, 6))
        self.budget_mode_combo.bind("<<ComboboxSelected>>", self._on_budget_mode_changed)
        self.budget_currency_var = tk.StringVar(value="USD")
        self.budget_currency_combo = ttk.Combobox(
            budget_row,
            textvariable=self.budget_currency_var,
            values=("USD", "CNY"),
            state="readonly",
            width=6,
            font=F_SMALL,
        )
        self.budget_currency_combo.grid(row=0, column=3, padx=(0, 6))
        self.budget_unit_label = tk.Label(
            budget_row,
            text="",
            bg=CARD,
            fg=MUTED,
            font=F_SMALL,
        )
        self.budget_unit_label.grid(row=0, column=3, padx=(0, 6))
        tk.Label(
            budget_row,
            text="stops all workers when reached",
            bg=CARD,
            fg=MUTED,
            font=F_SMALL,
        ).grid(row=0, column=4, sticky="w", padx=(6, 0))
        self._on_budget_mode_changed()

        tk.Label(
            body,
            text="Ctrl+Enter runs. Confirm mode makes the Manager restate your command before any worker starts.",
            bg=CARD,
            fg=MUTED,
            font=F_SMALL,
            justify="left",
        ).pack(fill="x", pady=(6, 0))
        return card

    def _on_model_selected(self, _event: Any = None) -> None:
        model_id = deepseek_models.id_for_display(self.model_var.get())
        choice = deepseek_models.find(model_id)
        if choice is not None:
            self.model_note.configure(
                text=(
                    f"{choice.label} ({choice.id}) — {choice.summary}. "
                    "Applies to the Manager and every worker in the next run."
                )
            )
        else:
            self.model_note.configure(
                text=(
                    "Uses the DeepSeek model configured as the DSH default. "
                    "Choose a model above to override it for this run."
                )
            )

    def _on_budget_mode_changed(self, _event: Any = None) -> None:
        if not hasattr(self, "budget_unit_label"):
            return
        if self.budget_mode_var.get() == "Limit tokens":
            self.budget_currency_combo.grid_remove()
            self.budget_unit_label.configure(text="million tokens")
            self.budget_unit_label.grid()
        else:
            self.budget_unit_label.grid_remove()
            self.budget_currency_combo.grid()

    def _build_workflow_card(self, parent: tk.Widget) -> tk.Frame:
        card, body, _ = self._card(parent, "Live workflow", "Manager → plan → workers → briefing")
        steps = tk.Frame(body, bg=CARD)
        steps.pack(fill="x", pady=(0, 6))
        order = [("manager", "Manager"), ("plan", "Plan"), ("workers", "Workers"), ("briefing", "Briefing"), ("done", "Done")]
        for index, (key, label) in enumerate(order):
            lbl = tk.Label(steps, text=f"● {label}", bg=CARD, fg=MUTED, font=F_SMALL)
            lbl.pack(side="left")
            self.step_labels[key] = lbl
            if index < len(order) - 1:
                tk.Label(steps, text="—", bg=CARD, fg=BUTTON_HOVER, font=F_SMALL).pack(
                    side="left", padx=4
                )
        self.plan_label = tk.Label(
            body,
            text="No plan yet.",
            bg=CARD,
            fg=MUTED,
            font=F_BODY,
            wraplength=560,
            justify="left",
            anchor="w",
        )
        self.plan_label.pack(fill="x", pady=(0, 6))

        canvas_frame = tk.Frame(body, bg=CARD)
        canvas_frame.pack(fill="both", expand=True)
        self.workers_canvas = tk.Canvas(
            canvas_frame, bg=CARD, highlightthickness=0, height=200
        )
        scrollbar = ttk.Scrollbar(canvas_frame, orient="vertical", command=self.workers_canvas.yview)
        self.workers_canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.workers_canvas.pack(side="left", fill="both", expand=True)
        self.workers_inner = tk.Frame(self.workers_canvas, bg=CARD)
        self.workers_window = self.workers_canvas.create_window(
            (0, 0), window=self.workers_inner, anchor="nw"
        )
        self.workers_inner.bind(
            "<Configure>",
            lambda _e: self.workers_canvas.configure(scrollregion=self.workers_canvas.bbox("all")),
        )
        self.workers_canvas.bind(
            "<Configure>",
            lambda e: self.workers_canvas.itemconfigure(self.workers_window, width=e.width),
        )
        self.workers_canvas.bind("<Button-4>", lambda _e: self.workers_canvas.yview_scroll(-3, "units"))
        self.workers_canvas.bind("<Button-5>", lambda _e: self.workers_canvas.yview_scroll(3, "units"))
        return card

    def _build_results_card(self, parent: tk.Widget) -> tk.Frame:
        card, body, _ = self._card(parent, "Results", "direct links to result folders and files")
        top = tk.Frame(body, bg=CARD)
        top.pack(fill="x")
        self.work_name_label = tk.Label(top, text="Work name: —", bg=CARD, fg=TEXT, font=F_BOLD)
        self.work_name_label.pack(side="left")
        self.open_folder_button = self._button(
            top, "Open results folder", self.open_results_folder, small=True
        )
        self.open_folder_button.pack(side="right")
        self.copy_path_button = self._button(
            top, "Copy path", self.copy_results_path, small=True
        )
        self.copy_path_button.pack(side="right", padx=(0, 6))
        self.results_path_label = tk.Label(
            body,
            text="No results yet.",
            bg=CARD,
            fg=MUTED,
            font=F_SMALL,
            wraplength=560,
            justify="left",
            anchor="w",
        )
        self.results_path_label.pack(fill="x", pady=(3, 6))

        lower = tk.Frame(body, bg=CARD)
        lower.pack(fill="both", expand=True)
        left = tk.Frame(lower, bg=CARD)
        left.pack(side="left", fill="both", expand=True)
        tk.Label(left, text="Result files (double-click to open)", bg=CARD, fg=MUTED, font=F_SMALL).pack(
            anchor="w"
        )
        files_frame = tk.Frame(left, bg=CARD)
        files_frame.pack(fill="both", expand=True, pady=(2, 0))
        self.files_list = tk.Listbox(
            files_frame,
            height=4,
            font=F_SMALL,
            bg=FIELD,
            fg=TEXT,
            selectbackground=BLUE_BG,
            selectforeground=TEXT,
            relief="flat",
            highlightthickness=1,
            highlightbackground=BORDER,
            activestyle="none",
        )
        files_scroll = ttk.Scrollbar(files_frame, orient="vertical", command=self.files_list.yview)
        self.files_list.configure(yscrollcommand=files_scroll.set)
        files_scroll.pack(side="right", fill="y")
        self.files_list.pack(side="left", fill="both", expand=True)
        self.files_list.bind("<Double-Button-1>", self.open_selected_file)
        self.files_list.bind("<Return>", self.open_selected_file)

        right = tk.Frame(lower, bg=CARD)
        right.pack(side="left", fill="y", padx=(10, 0))
        tk.Label(right, text="Recent work-results", bg=CARD, fg=MUTED, font=F_SMALL).pack(anchor="w")
        self.recent_var = tk.StringVar()
        self.recent_combo = ttk.Combobox(
            right,
            textvariable=self.recent_var,
            values=[],
            state="readonly",
            width=22,
            font=F_SMALL,
        )
        self.recent_combo.pack(pady=(2, 4))
        self._button(right, "Open folder", self.open_recent_result, small=True).pack(anchor="w")
        self._button(right, "Load files", self.load_recent_result, small=True).pack(
            anchor="w", pady=(4, 0)
        )
        return card

    def _build_dashboard_card(self, parent: tk.Widget) -> tk.Frame:
        card, body, _ = self._card(parent, "Dashboard", "live run overview")
        body.grid_columnconfigure(0, weight=1, uniform="dash")
        body.grid_columnconfigure(1, weight=1, uniform="dash")
        body.grid_columnconfigure(2, weight=1, uniform="dash")
        self.metric_labels: dict[str, tk.Label] = {}
        specs = [
            ("phase", "Phase", "Idle"),
            ("elapsed", "Elapsed", "00:00"),
            ("agents", "Agents (active/total)", "0 / 0"),
            ("completed", "Completed", "0"),
            ("failed", "Failed", "0"),
            ("manager", "Manager thread", "—"),
        ]
        for index, (key, caption, default) in enumerate(specs):
            tile = tk.Frame(body, bg=FIELD, highlightbackground=BORDER, highlightthickness=1)
            tile.grid(row=index // 3, column=index % 3, sticky="nsew", padx=3, pady=3)
            value = tk.Label(
                tile,
                text=default,
                bg=FIELD,
                fg=TEXT,
                font=F_METRIC,
                anchor="w",
                justify="left",
                wraplength=150,
            )
            value.pack(fill="x", padx=8, pady=(5, 0))
            tk.Label(tile, text=caption, bg=FIELD, fg=MUTED, font=F_SMALL, anchor="w").pack(
                fill="x", padx=8, pady=(0, 5)
            )
            self.metric_labels[key] = value
        self.progress = ttk.Progressbar(body, mode="determinate", maximum=100)
        self.progress.grid(row=2, column=0, columnspan=3, sticky="ew", padx=3, pady=(4, 0))
        self._build_usage_panel(body)
        return card

    def _build_usage_panel(self, body: tk.Frame) -> None:
        """Add the token-usage / cost / usage-rate section under the dashboard tiles."""
        section = tk.Frame(body, bg=CARD)
        section.grid(row=3, column=0, columnspan=3, sticky="ew", padx=3, pady=(8, 0))
        header = tk.Frame(section, bg=CARD)
        header.pack(fill="x")
        tk.Label(header, text="Token usage & estimated cost", bg=CARD, fg=TEXT, font=F_BOLD).pack(
            side="left"
        )
        self.usage_note = tk.Label(
            header, text="reading DSH session logs", bg=CARD, fg=MUTED, font=F_SMALL
        )
        self.usage_note.pack(side="right")

        tiles = tk.Frame(section, bg=CARD)
        tiles.pack(fill="x", pady=(4, 0))
        for column in range(4):
            tiles.grid_columnconfigure(column, weight=1, uniform="usage")
        specs = [
            ("tokens", "Tokens", "0"),
            ("cost", "Est. cost", "$0.0000"),
            ("rate", "Rate (60 s)", "0 tok/min"),
            ("cost_rate", "Cost / hour", "$0.00"),
        ]
        self.usage_metric_labels = {}
        for column, (key, caption, default) in enumerate(specs):
            tile = tk.Frame(tiles, bg=FIELD, highlightbackground=BORDER, highlightthickness=1)
            tile.grid(row=0, column=column, sticky="nsew", padx=2, pady=2)
            value = tk.Label(
                tile,
                text=default,
                bg=FIELD,
                fg=TEXT,
                font=F_METRIC,
                anchor="w",
                justify="left",
                wraplength=118,
            )
            value.pack(fill="x", padx=6, pady=(4, 0))
            tk.Label(tile, text=caption, bg=FIELD, fg=MUTED, font=F_SMALL, anchor="w").pack(
                fill="x", padx=6, pady=(0, 4)
            )
            self.usage_metric_labels[key] = value

        tree_frame = tk.Frame(section, bg=CARD)
        tree_frame.pack(fill="x", pady=(6, 0))
        columns = ("model", "calls", "input", "cache", "output", "tokens", "cost")
        headings = {
            "model": ("Model", 135, "w"),
            "calls": ("Calls", 36, "e"),
            "input": ("Input", 60, "e"),
            "cache": ("Cache", 64, "e"),
            "output": ("Output", 54, "e"),
            "tokens": ("Tokens", 66, "e"),
            "cost": ("Est. cost", 62, "e"),
        }
        try:
            style = ttk.Style()
            style.configure(
                "Usage.Treeview",
                font=F_SMALL,
                rowheight=19,
                background=FIELD,
                fieldbackground=FIELD,
                foreground=TEXT,
            )
            style.configure("Usage.Treeview.Heading", font=F_SMALL)
            style_name = "Usage.Treeview"
        except tk.TclError:
            style_name = "Treeview"
        self.usage_tree = ttk.Treeview(
            tree_frame, columns=columns, show="headings", height=3, style=style_name
        )
        for column, (title, width, anchor) in headings.items():
            self.usage_tree.heading(column, text=title)
            self.usage_tree.column(
                column, width=width, minwidth=36, anchor=anchor, stretch=(column == "model")
            )
        usage_scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.usage_tree.yview)
        self.usage_tree.configure(yscrollcommand=usage_scroll.set)
        usage_scroll.pack(side="right", fill="y")
        self.usage_tree.pack(side="left", fill="x", expand=True)
        tk.Label(
            section,
            text="Estimated from DeepSeek list prices (USD / 1M tokens, peak-aware). "
            "Override with CEREALBOX_PRICING.",
            bg=CARD,
            fg=MUTED,
            font=F_SMALL,
            anchor="w",
            justify="left",
            wraplength=480,
        ).pack(fill="x", pady=(4, 0))

    def _build_manager_card(self, parent: tk.Widget) -> tk.Frame:
        card, body, _ = self._card(
            parent, "Manager live", "triage result and progress updates during the run"
        )
        frame = tk.Frame(body, bg=CARD)
        frame.pack(fill="both", expand=True)
        self.manager_text = tk.Text(
            frame,
            height=8,
            wrap="word",
            font=F_BODY,
            bg=FIELD,
            fg=TEXT,
            relief="flat",
            highlightthickness=1,
            highlightbackground=BORDER,
            padx=8,
            pady=6,
            state="disabled",
        )
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.manager_text.yview)
        self.manager_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.manager_text.pack(side="left", fill="both", expand=True)
        self.manager_text.tag_configure("meta", foreground=MUTED, font=F_SMALL)
        self.manager_text.tag_configure("plan", foreground=ACCENT_DARK)
        self.manager_text.tag_configure("progress", foreground=TEXT)
        self.manager_text.tag_configure("warning", foreground=AMBER)
        self.manager_text.tag_configure("error", foreground=RED)
        self.manager_text.tag_configure("info", foreground=MUTED)
        return card

    def _build_briefing_card(self, parent: tk.Widget) -> tk.Frame:
        card, body, _ = self._card(parent, "Final briefing", "written by the Manager after collection")
        frame = tk.Frame(body, bg=CARD)
        frame.pack(fill="both", expand=True)
        self.briefing_text = tk.Text(
            frame,
            height=7,
            wrap="word",
            font=F_BODY,
            bg=FIELD,
            fg=TEXT,
            relief="flat",
            highlightthickness=1,
            highlightbackground=BORDER,
            padx=8,
            pady=6,
            state="disabled",
        )
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.briefing_text.yview)
        self.briefing_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.briefing_text.pack(side="left", fill="both", expand=True)
        self._set_text(self.briefing_text, "The Manager's final briefing will appear here.")
        return card

    def _build_summary_page(self, parent: tk.Widget) -> None:
        outer = tk.Frame(parent, bg=BG)
        outer.pack(fill="both", expand=True, padx=12, pady=10)
        outer.grid_columnconfigure(0, weight=1)
        outer.grid_rowconfigure(1, weight=1)

        top_card, top_body, _ = self._card(
            outer,
            "Work summary",
            "all works summarized by Cereal Box in brief, natural language",
        )
        top_card.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        tk.Label(
            top_body,
            text=(
                "Summarize every work under work-results into a short, plain-language update. "
                "Cereal Box reads the collected work folders and asks the manager to write the summary."
            ),
            bg=CARD,
            fg=MUTED,
            font=F_SMALL,
            wraplength=760,
            justify="left",
            anchor="w",
        ).pack(fill="x", pady=(0, 8))
        actions = tk.Frame(top_body, bg=CARD)
        actions.pack(fill="x")
        self.summarize_button = self._button(
            actions, "Summarize work", self.summarize_work, primary=True
        )
        self.summarize_button.pack(side="left")
        self.summary_status_label = tk.Label(
            actions,
            text="Press Summarize work to summarize all works.",
            bg=CARD,
            fg=MUTED,
            font=F_SMALL,
            anchor="w",
            justify="left",
        )
        self.summary_status_label.pack(side="left", padx=(10, 0))
        self.summary_file_label = tk.Label(
            top_body,
            text="",
            bg=CARD,
            fg=MUTED,
            font=F_SMALL,
            anchor="w",
            justify="left",
        )
        self.summary_file_label.pack(fill="x", pady=(6, 0))

        text_card, text_body, _ = self._card(
            outer, "Summary", "written by the Cereal Box manager"
        )
        text_card.grid(row=1, column=0, sticky="nsew")
        frame = tk.Frame(text_body, bg=CARD)
        frame.pack(fill="both", expand=True)
        self.summary_text = tk.Text(
            frame,
            height=18,
            wrap="word",
            font=F_BODY,
            bg=FIELD,
            fg=TEXT,
            relief="flat",
            highlightthickness=1,
            highlightbackground=BORDER,
            padx=10,
            pady=8,
            state="disabled",
        )
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.summary_text.yview)
        self.summary_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.summary_text.pack(side="left", fill="both", expand=True)
        self._set_text(
            self.summary_text,
            "No summary yet. Press Summarize work above to ask Cereal Box to summarize all works.",
        )

    # --------------------------------------------------------------- helpers
    @staticmethod
    def _set_text(widget: tk.Text, text: str) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.configure(state="disabled")

    @staticmethod
    def _format_elapsed(seconds: float) -> str:
        total = int(seconds)
        return f"{total // 60:02d}:{total % 60:02d}"

    def append_raw(self, line: str) -> None:
        self.log_lines.append(line)
        if len(self.log_lines) > 5000:
            self.log_lines = self.log_lines[-4000:]
        if self.log_text is not None:
            try:
                self.log_text.configure(state="normal")
                self.log_text.insert("end", line)
                self.log_text.see("end")
                self.log_text.configure(state="disabled")
            except tk.TclError:
                self.log_window = None
                self.log_text = None

    # ------------------------------------------------------------ run control
    def choose_workspace(self) -> None:
        if self.is_running() or self.is_summarizing():
            messagebox.showinfo("Cereal Box", "Stop the current run before changing the workspace.", parent=self.root)
            return
        chosen = filedialog.askdirectory(
            initialdir=str(self.workspace_root), title="Choose the cereal-box workspace folder", parent=self.root
        )
        if not chosen:
            return
        root = Path(chosen).expanduser().resolve()
        if not getattr(sys, "frozen", False) and not (root / "pipeline.py").is_file():
            messagebox.showerror(
                "Cereal Box",
                f"pipeline.py was not found in {root}.\n"
                "The workspace must contain the Cereal Box pipeline components.",
                parent=self.root,
            )
            return
        self.workspace_root = root
        self.state = StationState(root)
        self.usage_tracker.reset()
        self._usage_last_refresh = 0.0
        self.workspace_label.configure(text=str(root))
        self.refresh_recent_results()
        self.refresh_all()

    def is_running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def start_run(self) -> None:
        if self.is_running() or self.is_summarizing():
            return
        request = self.request_text.get("1.0", "end").strip()
        if not request:
            messagebox.showinfo("Cereal Box", "Describe what you want the Manager to do first.", parent=self.root)
            return
        if not getattr(sys, "frozen", False) and not self.init_script.is_file():
            messagebox.showerror(
                "Cereal Box",
                f"init.py was not found at {self.init_script}.",
                parent=self.root,
            )
            return
        if not getattr(sys, "frozen", False) and not (self.workspace_root / "pipeline.py").is_file():
            messagebox.showerror(
                "Cereal Box",
                f"pipeline.py was not found in {self.workspace_root}.\n"
                "Use Change… in the Request card to pick a workspace that contains the pipeline.",
                parent=self.root,
            )
            return
        if not apikey_store.key_status()["configured"]:
            messagebox.showwarning(
                "Cereal Box",
                "No DeepSeek API key is configured. The Manager and workers cannot run without one.\n\n"
                "Open the API key dialog to save and test a key.",
                parent=self.root,
            )
            self.open_api_dialog()
            return
        try:
            interval = float(self.interval_var.get() or 0)
        except ValueError:
            interval = 25.0
        interval = max(0.0, min(600.0, interval))

        def int_option(variable: tk.StringVar, default: int, low: int, high: int) -> int:
            try:
                value = int(variable.get())
            except (TypeError, ValueError):
                value = default
            return max(low, min(high, value))

        def float_option(variable: tk.StringVar, default: float, low: float, high: float) -> float:
            try:
                value = float(variable.get())
            except (TypeError, ValueError):
                value = default
            return max(low, min(high, value))

        parallel = int_option(self.parallel_var, 3, 1, 8)
        max_actions = int_option(self.max_actions_var, 60, 5, 200)
        max_images = int_option(self.max_images_var, 3, 0, 10)
        max_searches = int_option(self.max_searches_var, 8, 0, 30)
        max_fetches = int_option(self.max_fetches_var, 6, 0, 30)
        max_builds = int_option(self.max_builds_var, 4, 0, 20)
        budget_mode = (
            "tokens" if self.budget_mode_var.get() == "Limit tokens" else "cost"
        )
        budget_amount = float_option(self.total_budget_var, 5.0, 0.01, 1_000_000.0)
        if budget_mode == "tokens":
            total_budget_value: float | int = int(budget_amount * 1_000_000)
        else:
            total_budget_value = budget_amount
        budget_currency = self.budget_currency_var.get() or "USD"
        temp = tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", prefix="cereal-box-request-", delete=False, encoding="utf-8"
        )
        temp.write(request)
        temp.close()
        self.request_file = Path(temp.name)

        command = [
            *_init_command(self.init_script),
            "--root",
            str(self.workspace_root),
            "--events",
            "--request-file",
            str(self.request_file),
            "--progress-interval",
            str(interval),
            "--max-parallel",
            str(parallel),
            "--max-actions",
            str(max_actions),
            "--max-read-image",
            str(max_images),
            "--max-web-search",
            str(max_searches),
            "--max-web-fetch",
            str(max_fetches),
            "--max-heavy-artifacts",
            str(max_builds),
            "--max-tokens",
            "0",
            "--total-budget-mode",
            budget_mode,
            "--total-budget",
            str(total_budget_value),
            "--budget-currency",
            budget_currency,
        ]
        if self.reuse_var.get():
            command.append("--reuse-manager-thread")
        if not self.browser_var.get():
            command.append("--no-browser")
        if self.confirm_var.get():
            command.append("--confirm-mode")
        model_id = deepseek_models.id_for_display(self.model_var.get())
        if model_id:
            command.extend(["--model", model_id])

        self.state.begin(request)
        self.usage_tracker.reset()
        self._usage_last_refresh = 0.0
        self.user_stopped = False
        self.confirm_refine_requested = False
        self.reports_shown = 0
        self.briefing_shown = ""
        self.results_scanned_for = ""
        self._clear_worker_cards()
        self._set_text(self.manager_text, "")
        self._set_text(self.briefing_text, "Running… the final briefing will appear here.")
        self.request_text.configure(state="disabled")
        self.run_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.refresh_all()

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        try:
            self.process = subprocess.Popen(
                command,
                cwd=str(self.workspace_root),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
                start_new_session=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            self.process = None
            self._finish_without_process()
            messagebox.showerror("Cereal Box", f"Could not start the Manager: {exc}", parent=self.root)
            return

        threading.Thread(target=self._read_process, daemon=True).start()

    def _read_process(self) -> None:
        process = self.process
        if process is None or process.stdout is None:
            self.messages.put(("exit", 1))
            return
        try:
            for line in process.stdout:
                self.messages.put(("line", line))
        except Exception as exc:
            self.messages.put(("line", f"[Cereal Box] process read error: {exc}\n"))
        finally:
            returncode = process.wait()
            self.messages.put(("exit", returncode))

    # ----------------------------------------------------------- work summary
    def is_summarizing(self) -> bool:
        return self.summary_busy or (
            self.summary_process is not None and self.summary_process.poll() is None
        )

    def summarize_work(self) -> None:
        """Ask the manager, in a child process, to summarize all collected works."""
        if self.is_running() or self.is_summarizing():
            return
        if not getattr(sys, "frozen", False) and not self.init_script.is_file():
            messagebox.showerror(
                "Cereal Box",
                f"init.py was not found at {self.init_script}.",
                parent=self.root,
            )
            return
        if not getattr(sys, "frozen", False) and not (self.workspace_root / "pipeline.py").is_file():
            messagebox.showerror(
                "Cereal Box",
                f"pipeline.py was not found in {self.workspace_root}.\n"
                "Use Change… in the Request card to pick a workspace that contains the pipeline.",
                parent=self.root,
            )
            return
        if not apikey_store.key_status()["configured"]:
            messagebox.showwarning(
                "Cereal Box",
                "No DeepSeek API key is configured. Cereal Box needs one to ask the manager "
                "for the summary.\n\nOpen the API key dialog to save and test a key.",
                parent=self.root,
            )
            self.open_api_dialog()
            return

        self.summary_busy = True
        self.summary_path = None
        self.summary_file_label.configure(text="")
        self.summary_status_label.configure(
            text="Starting the Cereal Box manager…", fg=ACCENT_DARK
        )
        self._set_text(
            self.summary_text,
            "Cereal Box is collecting all works and asking the manager for a brief summary…",
        )
        self._refresh_controls()

        command = [
            *_init_command(self.init_script),
            "--root",
            str(self.workspace_root),
            "--summarize-works",
            "--events",
            "--no-browser",
        ]
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        try:
            self.summary_process = subprocess.Popen(
                command,
                cwd=str(self.workspace_root),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
                start_new_session=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            self.summary_process = None
            self.summary_busy = False
            self.summary_status_label.configure(text="Could not start the summary.", fg=RED)
            self._set_text(self.summary_text, f"Could not start the summary: {exc}")
            self._refresh_controls()
            messagebox.showerror("Cereal Box", f"Could not start the summary: {exc}", parent=self.root)
            return
        threading.Thread(target=self._read_summary_process, daemon=True).start()

    def _read_summary_process(self) -> None:
        process = self.summary_process
        if process is None or process.stdout is None:
            self.messages.put(("summary_exit", 1))
            return
        try:
            for line in process.stdout:
                self.messages.put(("summary_line", line))
        except Exception as exc:
            self.messages.put(
                ("summary_line", f"[Cereal Box] summary read error: {exc}\n")
            )
        finally:
            self.messages.put(("summary_exit", process.wait()))

    def handle_summary_line(self, line: str) -> None:
        raw = line.rstrip("\n")
        event = parse_event_line(line)
        if event is None:
            if raw.strip():
                self.append_raw(line)
            return
        kind = event.get("event")
        if kind == "summary_started":
            works = event.get("works") or []
            if works:
                self.summary_status_label.configure(
                    text=f"Cereal Box is summarizing {len(works)} work(s)…", fg=ACCENT_DARK
                )
            else:
                self.summary_status_label.configure(
                    text="No completed works found yet.", fg=AMBER
                )
        elif kind == "manager_ready":
            self.summary_status_label.configure(
                text="Cereal Box manager is reading all works…", fg=ACCENT_DARK
            )
        elif kind == "manager_prompt" and event.get("label") == "WORK SUMMARY":
            self.summary_status_label.configure(
                text="Cereal Box manager is writing the summary…", fg=ACCENT_DARK
            )
        elif kind == "manager_answer" and event.get("label") == "WORK SUMMARY":
            self._set_text(self.summary_text, str(event.get("text", "")))
        elif kind == "works_summary":
            text = str(event.get("text", ""))
            if text:
                self._set_text(self.summary_text, text)
            saved = str(event.get("summary_path", "") or "")
            if saved:
                self.summary_path = Path(saved)
                self.summary_file_label.configure(text=f"Saved to {saved}")
                self.summary_status_label.configure(text="Summary ready.", fg=GREEN)
            else:
                self.summary_status_label.configure(
                    text="Nothing to summarize yet.", fg=AMBER
                )
        elif kind == "error":
            self.summary_status_label.configure(text="Summary failed.", fg=RED)
            self._set_text(
                self.summary_text,
                f"Could not summarize the works.\n\n{event.get('message', 'unknown error')}",
            )
        elif kind == "done":
            self.summary_busy = False
            if event.get("error"):
                self.summary_status_label.configure(text="Summary failed.", fg=RED)
            self._refresh_controls()
        self.refresh_all()

    def finish_summary(self, returncode: int) -> None:
        self.summary_process = None
        was_busy = self.summary_busy
        self.summary_busy = False
        if was_busy and returncode != 0:
            self.summary_status_label.configure(
                text=f"Summary failed (exit code {returncode}).", fg=RED
            )
        self._refresh_controls()

    def stop_run(self) -> None:
        if not self.is_running() or self.process is None:
            return
        if not messagebox.askyesno(
            "Stop run",
            "Stop the current run and close its Manager/worker processes?",
            parent=self.root,
        ):
            return
        self.user_stopped = True
        self.state._add_report("warning", "USER", "Stopped the current run.")
        self._terminate_process_group()

    def _terminate_process_group(self) -> None:
        """Interrupt the run so init/pipeline clean up their workers, then hard-stop if needed."""
        process = self.process
        if process is None:
            return
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGINT)
        except Exception:
            try:
                process.terminate()
            except Exception:
                pass

        def escalate() -> None:
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    return
                time.sleep(0.25)
            if process.poll() is None:
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                except Exception:
                    try:
                        process.kill()
                    except Exception:
                        pass

        threading.Thread(target=escalate, name="stop-escalate", daemon=True).start()

    def _finish_without_process(self) -> None:
        self.process = None
        if self.state.running:
            self.state.running = False
            self.state.finished_at = time.time()
            self.state.phase = "aborted" if self.user_stopped else "done_with_errors"
            self.state.manager["status"] = "closed"
        if self.request_file is not None:
            try:
                self.request_file.unlink()
            except OSError:
                pass
            self.request_file = None
        self.request_text.configure(state="normal")
        if getattr(self, "confirm_refine_requested", False):
            self.confirm_refine_requested = False
            try:
                self.request_text.focus_set()
                self.request_text.mark_set("insert", "end-1c")
            except tk.TclError:
                pass
        self.run_button.configure(state="normal")
        self.stop_button.configure(state="disabled")
        self.refresh_all()
        self.refresh_recent_results()

    # ------------------------------------------------------------ event pump
    def drain_queue(self) -> None:
        try:
            while True:
                kind, payload = self.messages.get_nowait()
                if kind == "line":
                    self.handle_line(str(payload))
                elif kind == "exit":
                    self.handle_process_exit(int(payload))
                elif kind == "summary_line":
                    self.handle_summary_line(str(payload))
                elif kind == "summary_exit":
                    self.finish_summary(int(payload))
        except queue.Empty:
            pass
        self.root.after(100, self.drain_queue)

    def handle_line(self, line: str) -> None:
        raw = line.rstrip("\n")
        event = parse_event_line(line)
        if event is None:
            if raw.strip():
                self.append_raw(line)
            return
        if event.get("event") in {"worker_collected", "briefing", "done", "pipeline_finished"}:
            self.results_scanned_for = ""
        self.state.apply_event(event)
        if event.get("event") == "confirm_agents":
            self._ask_agent_confirmation(event)
        if event.get("event") == "confirm_mode_request":
            self._ask_command_confirmation(event)
        self.refresh_all()

    def _ask_agent_confirmation(self, event: dict[str, Any]) -> None:
        count = event.get("count")
        reason = event.get("reason", "")
        message = event.get("message") or (
            f"The Manager requested {count} agents in one go, which is more than 5."
        )
        proceed = messagebox.askyesno(
            "More than 5 agents requested",
            f"{message}\n\nReason given: {reason}\n\nProceed with {count} agents?",
            parent=self.root,
            default=messagebox.NO,
        )
        if self.process is None or self.process.stdin is None:
            return
        try:
            self.process.stdin.write("yes\n" if proceed else "no\n")
            self.process.stdin.flush()
        except Exception:
            pass

    def _ask_command_confirmation(self, event: dict[str, Any]) -> None:
        """Show the Manager's understanding and let the user confirm or refine."""
        if self.process is None or self.process.stdin is None:
            return
        existing = getattr(self, "_confirm_dialog", None)
        if existing is not None and self._window_alive(existing):
            return
        understanding = str(event.get("text", "")).strip() or "(the Manager returned no restatement)"
        dialog = tk.Toplevel(self.root)
        self._confirm_dialog = dialog
        dialog.title("Confirm command")
        dialog.configure(bg=BG)
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.protocol("WM_DELETE_WINDOW", lambda: respond("refine"))

        body = tk.Frame(dialog, bg=CARD, padx=18, pady=16)
        body.pack(fill="both", expand=True, padx=1, pady=1)
        tk.Label(
            body,
            text="Manager's understanding of your command",
            bg=CARD,
            fg=MUTED,
            font=F_SMALL,
            anchor="w",
        ).pack(fill="x")
        text = tk.Text(
            body,
            height=8,
            width=64,
            wrap="word",
            font=F_BODY,
            bg=FIELD,
            fg=TEXT,
            relief="flat",
            highlightthickness=1,
            highlightbackground=BORDER,
            padx=10,
            pady=8,
        )
        text.pack(fill="both", expand=True, pady=(8, 14))
        text.insert("1.0", understanding)
        text.configure(state="disabled")

        buttons = tk.Frame(body, bg=CARD)
        buttons.pack(fill="x")
        tk.Label(
            buttons,
            text="No workers have started yet.",
            bg=CARD,
            fg=MUTED,
            font=F_SMALL,
        ).pack(side="left")

        def respond(answer: str) -> None:
            try:
                if self.process is not None and self.process.stdin is not None:
                    self.process.stdin.write(answer + "\n")
                    self.process.stdin.flush()
            except Exception:
                pass
            if answer == "confirm":
                self.state._add_report("info", "USER", "Confirmed the command understanding.")
            else:
                self.confirm_refine_requested = True
                self.state._add_report(
                    "info", "USER", "Refine requested; no workers are being started."
                )
            try:
                dialog.grab_release()
                dialog.destroy()
            except tk.TclError:
                pass

        self._button(buttons, "Refine command", lambda: respond("refine"), small=True).pack(
            side="right", padx=(8, 0)
        )
        self._button(buttons, "Confirm and run", lambda: respond("confirm"), primary=True).pack(
            side="right"
        )
        self.root.update_idletasks()
        try:
            x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - 620) // 2)
            y = self.root.winfo_rooty() + 140
            dialog.geometry(f"+{x}+{y}")
        except tk.TclError:
            pass
        dialog.grab_set()
        dialog.focus_set()

    def handle_process_exit(self, returncode: int) -> None:
        was_running = self.state.running
        if was_running:
            self.state.running = False
            self.state.finished_at = time.time()
            self.state.exit_code = returncode
            if self.user_stopped:
                self.state.phase = "aborted"
            else:
                self.state.phase = "done_with_errors"
                self.state.error = self.state.error or f"The pipeline process exited with code {returncode}."
                self.state._add_report(
                    "error",
                    "PROCESS",
                    f"The pipeline process exited with code {returncode} without a final report.",
                )
            self.state.manager["status"] = "closed"
        self._finish_without_process()

    # --------------------------------------------------------------- refresh
    def refresh_all(self) -> None:
        state = self.state
        self._refresh_steps()
        self._refresh_plan()
        self._refresh_workers()
        self._refresh_reports()
        self._refresh_briefing()
        self._refresh_results()
        self._refresh_dashboard()
        self._refresh_controls()

    def _refresh_steps(self) -> None:
        phase = self.state.phase
        done_order = {
            "idle": [],
            "starting": [],
            "manager": ["manager"],
            "triage": ["manager"],
            "planned": ["manager", "plan"],
            "workers": ["manager", "plan", "workers"],
            "briefing": ["manager", "plan", "workers", "briefing"],
            "done": ["manager", "plan", "workers", "briefing", "done"],
            "done_with_errors": ["manager", "plan", "workers", "briefing", "done"],
            "aborted": ["manager"],
            "error": ["manager"],
        }.get(phase, [])
        active = {
            "manager": "manager",
            "starting": "manager",
            "triage": "manager",
            "planned": "plan",
            "workers": "workers",
            "briefing": "briefing",
        }.get(phase)
        failed = phase in {"done_with_errors", "error", "aborted"}
        for key, label in self.step_labels.items():
            if key in done_order:
                color = RED if failed and key == "done" else GREEN
                label.configure(fg=color)
            elif key == active:
                label.configure(fg=ACCENT)
            else:
                label.configure(fg=MUTED)

    def _refresh_plan(self) -> None:
        plan = self.state.plan
        if plan is None:
            self.plan_label.configure(text="No plan yet.", fg=MUTED)
            return
        count = plan.get("agent_count", 0)
        summary = plan.get("summary") or "(no summary)"
        reason = plan.get("reason") or ""
        text = f"Work name: {plan.get('work_name')} · {count} worker(s)\n{summary}"
        if reason:
            text += f"\nReason for >5 agents: {reason}"
        self.plan_label.configure(text=text, fg=TEXT)

    def _clear_worker_cards(self) -> None:
        for card in self.worker_cards.values():
            card.destroy()
        self.worker_cards.clear()
        self.worker_widgets.clear()

    def _refresh_workers(self) -> None:
        for worker in self.state.sorted_workers():
            name = worker["name"]
            if name not in self.worker_cards:
                self._create_worker_card(name)
            self._update_worker_card(worker)

    def _create_worker_card(self, name: str) -> None:
        card = tk.Frame(
            self.workers_inner,
            bg=FIELD,
            highlightbackground=BORDER,
            highlightthickness=1,
            padx=8,
            pady=6,
        )
        card.pack(fill="x", pady=3, padx=1)
        top = tk.Frame(card, bg=FIELD)
        top.pack(fill="x")
        name_label = tk.Label(top, text=name, bg=FIELD, fg=TEXT, font=F_BOLD)
        name_label.pack(side="left")
        badge = tk.Label(top, text="pending", bg=GREY_BG, fg=MUTED, font=F_SMALL, padx=6, pady=1)
        badge.pack(side="left", padx=(8, 0))
        meta = tk.Label(top, text="", bg=FIELD, fg=MUTED, font=F_SMALL)
        meta.pack(side="left", padx=(8, 0))
        count = tk.Label(top, text="", bg=FIELD, fg=MUTED, font=F_SMALL)
        count.pack(side="right")
        command = tk.Label(
            card,
            text="",
            bg=FIELD,
            fg=TEXT,
            font=F_SMALL,
            wraplength=540,
            justify="left",
            anchor="w",
        )
        command.pack(fill="x", pady=(3, 0))
        action = tk.Label(
            card,
            text="Last action: —",
            bg=FIELD,
            fg=MUTED,
            font=F_SMALL,
            wraplength=540,
            justify="left",
            anchor="w",
        )
        action.pack(fill="x", pady=(2, 0))
        collected = tk.Label(
            card,
            text="",
            bg=FIELD,
            fg=GREEN,
            font=F_SMALL,
            wraplength=540,
            justify="left",
            anchor="w",
        )
        collected.pack(fill="x", pady=(2, 0))
        self.worker_cards[name] = card
        self.worker_widgets[name] = {
            "badge": badge,
            "meta": meta,
            "count": count,
            "command": command,
            "action": action,
            "collected": collected,
        }

    def _update_worker_card(self, worker: dict[str, Any]) -> None:
        widgets = self.worker_widgets.get(worker["name"])
        if not widgets:
            return
        status = worker.get("status", "pending")
        fg, bg = STATUS_COLORS.get(status, (MUTED, GREY_BG))
        widgets["badge"].configure(text=status, fg=fg, bg=bg)
        meta_parts = []
        if worker.get("port"):
            meta_parts.append(f"port {worker['port']}")
        if worker.get("session_id"):
            session = worker["session_id"]
            meta_parts.append(f"session {session[:8]}…" if len(session) > 8 else f"session {session}")
        widgets["meta"].configure(text=" · ".join(meta_parts))
        tokens = int(worker.get("token_total", 0) or 0)
        token_text = f"{tokens / 1_000_000:.2f}M" if tokens >= 1_000_000 else f"{tokens / 1_000:.1f}k"
        widgets["count"].configure(
            text=f"{worker.get('action_count', 0)} action(s) · {token_text} tokens"
        )
        widgets["command"].configure(text=worker.get("command") or "(no command yet)")
        last = worker.get("last_action") or "—"
        if len(last) > 180:
            last = last[:177] + "…"
        widgets["action"].configure(text=f"Last action: {last}")
        if worker.get("error"):
            widgets["action"].configure(text=f"Error: {worker['error']}", fg=RED)
        else:
            widgets["action"].configure(fg=MUTED)
        collected = worker.get("collected") or []
        widgets["collected"].configure(
            text=("Collected: " + ", ".join(collected)) if collected else ""
        )

    def _refresh_reports(self) -> None:
        while self.reports_shown < len(self.state.reports):
            report = self.state.reports[self.reports_shown]
            self.reports_shown += 1
            stamp = datetime.fromtimestamp(report["ts"]).strftime("%H:%M:%S")
            kind = report.get("kind", "info")
            text_widget = self.manager_text
            text_widget.configure(state="normal")
            if text_widget.index("end-1c") != "1.0":
                text_widget.insert("end", "\n")
            text_widget.insert("end", f"{stamp} · {report.get('label', '')}\n", "meta")
            text_widget.insert("end", report.get("text", "") + "\n", kind)
            text_widget.configure(state="disabled")
            text_widget.see("end")

    def _refresh_briefing(self) -> None:
        text = self.state.briefing_text
        if text and text != self.briefing_shown:
            self.briefing_shown = text
            self._set_text(self.briefing_text, text)

    def _refresh_results(self) -> None:
        state = self.state
        self.work_name_label.configure(text=f"Work name: {state.work_name or '—'}")
        results_dir = Path(state.results_dir) if state.results_dir else None
        exists = bool(results_dir and results_dir.is_dir())
        self.results_path_label.configure(
            text=str(results_dir) if results_dir else "No results yet."
        )
        self.open_folder_button.configure(state="normal" if exists else "disabled")
        self.copy_path_button.configure(state="normal" if state.results_dir else "disabled")
        self.header_results_button.configure(state="normal" if exists else "disabled")
        if results_dir is not None and str(results_dir) != self.results_scanned_for:
            self.results_scanned_for = str(results_dir) if exists else ""
            self._fill_files(results_dir if exists else None)

    def _fill_files(self, results_dir: Path | None) -> None:
        self.files_list.delete(0, "end")
        self._result_file_paths: list[Path] = []
        if results_dir is None or not results_dir.is_dir():
            return
        paths: list[Path] = []
        try:
            for path in sorted(results_dir.rglob("*")):
                if path.is_file():
                    paths.append(path)
        except OSError:
            paths = []
        for path in paths:
            relative = path.relative_to(results_dir).as_posix()
            self._result_file_paths.append(path)
            self.files_list.insert("end", f"{relative}  ({path.stat().st_size} B)")

    def _refresh_dashboard(self) -> None:
        state = self.state
        counts = state.counts()
        phase = state.phase
        phase_short = {
            "idle": "Idle",
            "starting": "Starting",
            "manager": "Manager starting",
            "triage": "Planning",
            "planned": "Plan ready",
            "workers": "Workers running",
            "briefing": "Briefing",
            "done": "Done",
            "done_with_errors": "Finished with errors",
            "aborted": "Aborted",
            "error": "Error",
        }.get(phase, phase)
        self.metric_labels["phase"].configure(
            text=phase_short, fg=RED if phase in {"done_with_errors", "error"} else TEXT
        )
        self.metric_labels["elapsed"].configure(text=self._format_elapsed(state.elapsed))
        self.metric_labels["agents"].configure(
            text=f"{counts['active']} / {counts['total']}"
        )
        self.metric_labels["completed"].configure(text=str(counts["completed"]), fg=GREEN if counts["completed"] else TEXT)
        self.metric_labels["failed"].configure(text=str(counts["failed"]), fg=RED if counts["failed"] else TEXT)
        session = state.manager.get("session_id") or ""
        label = f"{session[:8]}…" if len(session) > 8 else (session or "—")
        self.metric_labels["manager"].configure(text=label)
        total = counts["total"]
        if total:
            done = counts["completed"] + counts["failed"]
            self.progress.configure(maximum=total, value=done)
        else:
            self.progress.configure(maximum=100, value=0)
        self._refresh_usage_panels()

    def _usage_session_ids(self) -> list[str]:
        """Session ids already tracked by the station's existing metrics."""
        ids: list[str] = []
        manager_id = str(self.state.manager.get("session_id") or "")
        if manager_id:
            ids.append(manager_id)
        for worker in self.state.sorted_workers():
            session_id = str(worker.get("session_id") or "")
            if session_id:
                ids.append(session_id)
        return ids

    def _refresh_usage_panels(self) -> None:
        """Refresh the token-per-model, cost and usage-rate dashboard panels."""
        if self.usage_tree is None or not hasattr(self, "usage_note"):
            return
        now = time.monotonic()
        if self._usage_last_refresh and now - self._usage_last_refresh < 1.0:
            return
        self._usage_last_refresh = now
        session_ids = self._usage_session_ids()
        try:
            snapshot = self.usage_tracker.refresh(session_ids)
        except Exception as exc:  # never let metrics break the run controls
            self.usage_note.configure(text=f"usage unavailable: {exc}")
            return

        labels = self.usage_metric_labels
        labels["tokens"].configure(text=usage_metrics.format_tokens(snapshot.total_tokens))
        labels["cost"].configure(
            text=usage_metrics.format_cost(snapshot.total_cost, complete=snapshot.cost_complete)
        )
        labels["rate"].configure(text=usage_metrics.format_rate(snapshot.tokens_per_minute))
        labels["cost_rate"].configure(text=f"${snapshot.cost_per_hour:,.3f}/hr")

        if not session_ids:
            note = "no sessions yet"
        elif snapshot.missing_sessions:
            note = f"{len(snapshot.missing_sessions)} session log(s) not found yet"
        elif snapshot.total_calls == 0:
            note = "waiting for the first model call…"
        else:
            note = (
                f"{snapshot.total_calls} calls · avg "
                f"{usage_metrics.format_tokens(snapshot.average_tokens_per_minute)} tok/min"
            )
        self.usage_note.configure(text=note)

        tree = self.usage_tree
        tree.delete(*tree.get_children())
        for model in snapshot.models:
            tree.insert(
                "",
                "end",
                values=(
                    model.model,
                    str(model.calls),
                    usage_metrics.format_tokens(model.input_tokens),
                    usage_metrics.format_tokens(
                        model.cache_read_tokens + model.cache_write_tokens
                    ),
                    usage_metrics.format_tokens(model.output_tokens),
                    usage_metrics.format_tokens(model.total_tokens),
                    usage_metrics.format_cost(
                        model.cost_usd, complete=model.unpriced_calls == 0
                    ),
                ),
            )

    def _refresh_controls(self) -> None:
        running = self.is_running()
        summarizing = self.is_summarizing()
        self.stop_button.configure(state="normal" if running else "disabled")
        if not running:
            try:
                if self.request_text.cget("state") == "disabled":
                    self.request_text.configure(state="normal")
            except tk.TclError:
                pass
        self.run_button.configure(
            state="disabled" if running or summarizing else "normal"
        )
        if hasattr(self, "summarize_button"):
            self.summarize_button.configure(
                state="disabled" if running or summarizing else "normal"
            )

    def refresh_api_status(self) -> None:
        status = apikey_store.key_status()
        if status["configured"]:
            self.api_button.configure(text="API key: configured ✓", bg=GREEN, fg=ON_STATUS)
        else:
            self.api_button.configure(text="API key: not set", bg=RED, fg=ON_STATUS)

    # --------------------------------------------------------------- results
    def refresh_recent_results(self) -> None:
        results_root = self.workspace_root / "work-results"
        names: list[str] = []
        if results_root.is_dir():
            try:
                directories = [p for p in results_root.iterdir() if p.is_dir()]
                directories.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                names = [p.name for p in directories]
            except OSError:
                names = []
        values = ["(latest run)"] + names
        self.recent_combo.configure(values=values)
        if self.recent_var.get() not in values:
            self.recent_var.set(values[0])

    def _selected_recent_dir(self) -> Path | None:
        name = self.recent_var.get()
        if not name or name == "(latest run)":
            if self.state.results_dir:
                candidate = Path(self.state.results_dir)
                if candidate.is_dir():
                    return candidate
            results_root = self.workspace_root / "work-results"
            if results_root.is_dir():
                directories = sorted(
                    (p for p in results_root.iterdir() if p.is_dir()),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                if directories:
                    return directories[0]
            return None
        return self.workspace_root / "work-results" / name

    def open_recent_result(self) -> None:
        path = self._selected_recent_dir()
        if path is None or not path.is_dir():
            messagebox.showinfo("Cereal Box", "No result folder found yet.", parent=self.root)
            return
        open_with_desktop(path)

    def load_recent_result(self) -> None:
        path = self._selected_recent_dir()
        if path is None or not path.is_dir():
            messagebox.showinfo("Cereal Box", "No result folder found yet.", parent=self.root)
            return
        self.state.results_dir = str(path)
        self.state.work_name = path.name
        self.results_scanned_for = ""
        self._refresh_results()

    def open_results_folder(self) -> None:
        if self.state.results_dir and Path(self.state.results_dir).is_dir():
            open_with_desktop(Path(self.state.results_dir))
        else:
            messagebox.showinfo("Cereal Box", "No results folder exists yet.", parent=self.root)

    def copy_results_path(self) -> None:
        if not self.state.results_dir:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(self.state.results_dir)
        self.root.update()

    def open_selected_file(self, _event: Any = None) -> None:
        selection = self.files_list.curselection()
        if not selection:
            return
        index = int(selection[0])
        paths = getattr(self, "_result_file_paths", [])
        if 0 <= index < len(paths):
            open_with_desktop(paths[index])

    # -------------------------------------------------------------- API/logs
    def open_api_dialog(self) -> None:
        if self._window_alive(self.api_dialog):
            self.api_dialog.lift()
            self.api_dialog.focus_set()
            return
        self.api_dialog = ApiKeyDialog(self)

    def show_raw_log(self) -> None:
        if self._window_alive(self.log_window):
            self.log_window.lift()
            self.log_window.focus_set()
            return
        window = tk.Toplevel(self.root)
        window.title("Cereal Box — raw log")
        window.geometry("900x500")
        window.configure(bg=CARD)
        frame = tk.Frame(window, bg=CARD)
        frame.pack(fill="both", expand=True, padx=8, pady=8)
        text = tk.Text(
            frame,
            wrap="word",
            font=F_MONO,
            bg=FIELD,
            fg=TEXT,
            relief="flat",
            highlightthickness=1,
            highlightbackground=BORDER,
            state="normal",
        )
        scroll = ttk.Scrollbar(frame, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        text.pack(side="left", fill="both", expand=True)
        text.insert("1.0", "".join(self.log_lines))
        text.see("end")
        text.configure(state="disabled")
        self.log_window = window
        self.log_text = text
        self._apply_ttk_theme(self.theme_mode == theme.DARK)

    @staticmethod
    def _window_alive(window: tk.Toplevel | None) -> bool:
        if window is None:
            return False
        try:
            return bool(window.winfo_exists())
        except tk.TclError:
            return False

    # ------------------------------------------------------------------ tick
    def tick(self) -> None:
        try:
            self._refresh_dashboard()
            if self.state.phase in {"idle"}:
                pass
            self.root.after(250, self.tick)
        except tk.TclError:
            pass

    def on_close(self) -> None:
        if self.is_running() and self.process is not None:
            if not messagebox.askyesno(
                "Quit Cereal Box",
                "A run is still active. Stop it and quit?",
                parent=self.root,
            ):
                return
            self._terminate_process_group()
        if self.summary_process is not None and self.summary_process.poll() is None:
            try:
                os.killpg(os.getpgid(self.summary_process.pid), signal.SIGTERM)
            except Exception:
                try:
                    self.summary_process.terminate()
                except Exception:
                    pass
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="cereal-box workspace folder containing init.py (default: folder containing this script)",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    default_root = Path(__file__).resolve().parent
    workspace = (args.root.expanduser().resolve() if args.root else default_root)
    init_script = workspace / "init.py"
    if not getattr(sys, "frozen", False) and not init_script.is_file():
        print(f"init.py not found in {workspace}; the station needs the Cereal Box components.", file=sys.stderr)
        return 1
    app = CerealBoxStation(workspace, init_script)
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
