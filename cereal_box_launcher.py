#!/usr/bin/env python3
"""Entry point for both ``python3 cereal_box_launcher.py`` and frozen builds.

The GUI normally launches ``init.py`` and ``pipeline.py`` as child Python
processes.  A PyInstaller one-file build has no separate python interpreter,
so the same executable re-enters itself through the two internal switches
below.  Source runs keep the normal, unchanged child-process behaviour.
"""

from __future__ import annotations

import shutil
import os
import sys
from pathlib import Path

RUNTIME_FILES = (
    "apikey_store.py",
    "cereal_box_gui.py",
    "cereal_events.py",
    "deepseek_models.py",
    "init.py",
    "manager_thread.py",
    "pipeline.py",
    "station_state.py",
    "theme.py",
    "usage_metrics.py",
    "cereal-box",
)


def _hide_windows_console() -> None:
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        hwnd = kernel32.GetConsoleWindow()
        if not hwnd:
            return
        # Only hide a console that belongs to us alone; never hide the user's
        # terminal when the app was started from a shell.
        count = kernel32.GetConsoleProcessList((ctypes.c_uint * 8)(), 8)
        if count <= 1:
            user32.ShowWindow(hwnd, 0)
    except Exception:
        pass


def _bundle_dir() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def _ensure_workspace() -> Path:
    """Create a writable runtime workspace beside the user's home folder."""
    workspace = Path.home() / "CerealBox"
    workspace.mkdir(parents=True, exist_ok=True)
    bundle = _bundle_dir()
    for name in RUNTIME_FILES:
        source = bundle / name
        destination = workspace / name
        if not source.is_file():
            continue
        try:
            if not destination.is_file() or destination.read_bytes() != source.read_bytes():
                shutil.copy2(source, destination)
        except OSError:
            pass
    source_assets = bundle / "assets"
    destination_assets = workspace / "assets"
    if source_assets.is_dir():
        destination_assets.mkdir(parents=True, exist_ok=True)
        for source in source_assets.rglob("*"):
            if source.is_file():
                target = destination_assets / source.relative_to(source_assets)
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.copy2(source, target)
                except OSError:
                    pass
    return workspace


def _ensure_std_streams() -> None:
    """Restore stdio for windowed child processes that were launched with pipes."""
    for name, fd, mode in (("stdin", 0, "r"), ("stdout", 1, "w"), ("stderr", 2, "w")):
        if getattr(sys, name) is not None:
            continue
        try:
            kwargs = {"encoding": "utf-8", "closefd": False}
            if mode == "w":
                kwargs["buffering"] = 1
            setattr(sys, name, open(fd, mode, **kwargs))
        except OSError:
            pass


def _ensure_dsh_home() -> None:
    """Make sure the folder that holds .credentials.yaml exists."""
    directory = Path(
        os.environ.get("DSH_HOME") or (Path.home() / ".dsh")
    ).expanduser()
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass


def main() -> int:
    argv = sys.argv[1:]
    if argv[:1] == ["--internal-init"]:
        _ensure_std_streams()
        import init

        return init.main(argv[1:])
    if argv[:1] == ["--internal-pipeline"]:
        _ensure_std_streams()
        import pipeline

        return pipeline.main(argv[1:])

    import cereal_box_gui

    if getattr(sys, "frozen", False):
        _hide_windows_console()
        _ensure_dsh_home()
        workspace = _ensure_workspace()
        return cereal_box_gui.main(["--root", str(workspace), *argv])
    return cereal_box_gui.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
