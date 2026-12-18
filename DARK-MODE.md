# Dark mode

Cereal Box's station window now has a light/dark theme toggle. The choice is
saved and applied automatically on the next launch.

## Files

| File | Role |
| --- | --- |
| `theme.py` | New. Holds the light and dark palettes, builds the colour map used to restyle live widgets, and reads/writes the saved preference. |
| `cereal_box_gui.py` | Palette names now come from `theme.py`; added the header toggle, live restyling, ttk dark styles, and preference loading. |

No other application file is touched. The light palette is the original one.

## Toggle

- Click **Switch to dark** in the top-right header to enter dark mode.
- Click **Switch to light** to return to the original light look.
- The preference is stored in `~/.config/cereal-box/theme.json`
  (`$XDG_CONFIG_HOME/cereal-box/theme.json` when set), e.g.
  `{"theme": "dark"}`. Set `CEREAL_BOX_THEME_FILE=/path/theme.json` to use a
  different file (handy for testing).
- The window opens in the saved mode; no restart is needed after toggling.

The toggle restyles the whole station window in place, including the header,
request/workflow/results/dashboard/manager/briefing cards, worker cards, text
fields, the API-key dialog, the raw-log window, and ttk scrollbars, comboboxes
and the progress bar. Existing run state, typed text, worker cards and open
windows are preserved.

## Verify

```bash
cd cereal-box
python3 -m py_compile cereal_box_gui.py theme.py
python3 -m unittest discover -s tests -v   # 65 tests
python3 tests/gui_smoke.py                 # needs a display
```

Manual checks:

1. Launch `./cereal-box`. The header shows **Switch to dark**.
2. Click it: panels, text areas, scrollbars and dialogs turn dark; the button
   now reads **Switch to light**.
3. Open the API-key dialog and the raw log in both modes; they follow the
   active theme.
4. Toggle back: the light theme is restored (including the original ttk
   scrollbars, combobox and progress bar).
5. Close and relaunch: the last selected theme is restored from
   `~/.config/cereal-box/theme.json`.
