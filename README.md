# MIDI Control

Macropad / keyboard audio control for PipeWire: a Voicemeeter-style mixer,
per-bus EQ, audio-format settings with live quality-loss detection, and a
background daemon that routes the MAIN / AUX buses to your outputs.

## New PC

1. Copy this whole folder anywhere (e.g. `~/.local/share/midi-control`).
2. Run `./install.sh` — it installs python3 + PyQt6 if needed and opens the app
   on the **Setup** page.
3. Press **Fix all**. It installs missing packages (one password prompt),
   creates the daemon's Python env (`~/.venv-midi`), the virtual sinks + EQ,
   the background service and app-menu launchers, then restarts PipeWire.
4. Pick your headphones / speakers / mic in **Audio Nodes**.
5. Pick your MIDI port and/or keyboard in the Input page, assign your own notes,
   knobs and keys in the mapping pages, then **Save and restart daemon**. Nothing is
   assigned by default.

Re-run the checks any time from the Setup page. Files it replaces or that
conflict are moved to `backup/`, never deleted.

## Layout

| File | What |
|---|---|
| `midi-control-gui.py` | MIDI Control Panel (`--setup` opens the Setup page) |
| `midi-control-daemon.py` | background service (MIDI/keys → routing, volume, mutes) |
| `mic_router.py` | Virtual Mic: real mic + apps picked with the Mixer's MIC button |
| `audio_eq.py` | EQ editor + `20-virt-eq.conf` writer |
| `eq_spectrum.py` | live spectrum behind the EQ curve (uses numpy if installed) |
| `audio_format.py` | device capabilities, loss analysis, format config writer |
| `setup_check.py` | Setup checks and fixes (also usable without the GUI) |
| `setup_ui.py` | Setup + Audio tabs |
| `ui_theme.py` | colour palette / theme |
| `virt-eq-gui.py` | standalone EQ window |

Settings live in `~/.config/midi-control/config.json`; PipeWire files the app
manages are listed at the top of `setup_check.py`.

## Development note

AI tools were used during the development of this project.
