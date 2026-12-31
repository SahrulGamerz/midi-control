#!/usr/bin/env bash
# Bootstrap MIDI Control on a new PC.
#
# The GUI itself needs python3 + PyQt6 before it can open, so this installs
# just those, then launches the app on its Setup tab — which installs and
# configures everything else (PipeWire bits, daemon env, service, launchers).
#
#   ./install.sh            (from wherever you put this folder)
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! python3 -c 'import PyQt6.QtWidgets' 2>/dev/null; then
    echo "Installing python3 + PyQt6 (needs sudo)…"
    if command -v pacman >/dev/null; then
        sudo pacman -S --needed --noconfirm python python-pyqt6
    elif command -v apt-get >/dev/null; then
        sudo apt-get update && sudo apt-get install -y python3 python3-pyqt6
    elif command -v dnf >/dev/null; then
        sudo dnf install -y python3 python3-pyqt6
    else
        echo "Unknown package manager — install python3 and PyQt6 yourself, then re-run." >&2
        exit 1
    fi
fi

chmod +x "$DIR"/*.py
exec python3 "$DIR/midi-control-gui.py" --setup
