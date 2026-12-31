#!/usr/bin/env python3
"""MIDI Control Panel — PyQt6 GUI for midi-control-daemon.py"""

import json
import math
import os
import signal
import subprocess
import sys
import time
from array import array
from pathlib import Path

from PyQt6.QtCore import (
    Qt, QTimer, QThread, pyqtSignal, QEvent, QObject, QPoint, QPointF, QProcess, QRectF, QSize,
)
from PyQt6.QtGui import QFont, QColor, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QComboBox, QSpinBox, QLineEdit,
    QTabWidget, QTableWidget, QTableWidgetItem, QHeaderView,
    QRadioButton, QButtonGroup, QGroupBox, QFormLayout,
    QFrame, QSizePolicy, QMessageBox, QAbstractItemView,
    QDialog, QDialogButtonBox, QTextEdit, QCheckBox, QListWidget,
    QListWidgetItem, QScrollArea, QSlider, QStackedWidget,
)

from audio_eq import CHAINS, EqDialog, EqEditor, eq_sink, pw_dump, save_conf
from mic_router import APPS_NODE, MIC_NODE, app_key, load_selection, set_app_selected
from ui_theme import C, apply_theme, fader_qss
from setup_ui import AudioTab, SetupTab

# ── paths ─────────────────────────────────────────────────────────────────────

CONFIG_PATH   = Path.home() / ".config/midi-control/config.json"
PID_FILE      = Path.home() / ".cache/midi-control.pid"
APP_DIR       = Path(__file__).resolve().parent
DAEMON_SCRIPT = APP_DIR / "midi-control-daemon.py"
VENV_PYTHON   = Path.home() / ".venv-midi/bin/python"
DAEMON_SERVICE = "midi-control-daemon.service"

# ── default config (nothing assigned; -1 / "" = not set) ───────────────

DEFAULT_CONFIG: dict = {
    "input_mode":      "KEYBOARD",
    "midi_port":       "",
    "keyboard_device": "",
    "keyboard_devices": [],
    "nodes": {
        "main":       "virt_output",
        "aux":        "virt_aux_output",
        "headphones": "",
        "speakers":   "",
        "mic":        "",
        "cava":       "",
    },
    "channel_swap": {},
    "aux_target": "headphones",
    "midi_map": {
        "prev":       {"type": "note", "value": -1},
        "play":       {"type": "note", "value": -1},
        "stop":       {"type": "note", "value": -1},
        "next":       {"type": "note", "value": -1},
        "aux_switch": {"type": "note", "value": -1},
        "mic_mute":   {"type": "note", "value": -1},
        "spk_mute":   {"type": "note", "value": -1},
        "hp_mute":    {"type": "note", "value": -1},
        "hp_vol":     {"type": "cc", "value": -1, "target_node": "headphones"},
        "spk_vol":    {"type": "cc", "value": -1, "target_node": "speakers"},
        "aux_vol":    {"type": "cc", "value": -1, "target_node": "aux"},
    },
    "key_map": {
        "aux_switch": "",
        "mic_mute":   "",
        "spk_mute":   "",
        "hp_mute":    "",
    },
    "smoothing": {
        "cc_deadzone": 2, "apply_interval_ms": 60, "vol_step": 2,
    },
    "key_vol":                  [],
    "app_vol_map":              [],
    "midi_key_map":             [],
    "keyboard_exclusive_grab":  False,
    "startup_delay_s":          0,
    "osd_timeout_ms":  900,
    "state_file":      "~/.cache/aux-target",
}

# ordered lists used by tabs
MIDI_NOTE_ACTIONS = [
    ("prev",       "Previous Track"),
    ("play",       "Play / Pause"),
    ("stop",       "Stop"),
    ("next",       "Next Track"),
    ("aux_switch", "AUX Switch"),
    ("hp_mute",    "Headphones Mute"),
    ("spk_mute",   "Speaker Mute"),
    ("mic_mute",   "Mic Mute"),
]

MIDI_CC_ACTIONS = [
    ("hp_vol",  "HP Volume (knob/encoder)"),
    ("spk_vol", "Speaker Volume (knob/encoder)"),
    ("aux_vol", "AUX Volume (knob/encoder)"),
]

# Role names shown in the volume-target dropdown (stored as target_node value)
VOL_ROLE_ITEMS = [
    ("headphones", "→ Headphones  (follows Audio Nodes)"),
    ("speakers",   "→ Speakers    (follows Audio Nodes)"),
    ("aux",        "→ AUX Output  (follows Audio Nodes)"),
    ("main",       "→ Main Output (follows Audio Nodes)"),
]

KB_ACTIONS = [
    ("aux_switch", "AUX Switch"),
    ("hp_mute",    "Headphones Mute"),
    ("spk_mute",   "Speaker Mute"),
    ("mic_mute",   "Mic Mute"),
]

NODE_ROLES = [
    ("main",       "Main Output",       "sink"),
    ("aux",        "AUX Output",        "sink"),
    ("headphones", "Headphones Sink",   "sink"),
    ("speakers",   "Speakers Sink",     "sink"),
    ("mic",        "Microphone Source", "source"),
    ("cava",       "CAVA Monitor",      "sink"),
]

# Roles that are real destinations a virt output (main/aux) gets routed to —
# these are the ones a left/right swap can meaningfully apply to.
_SWAPPABLE_ROLES = {"headphones", "speakers", "cava"}


# ── config helpers ────────────────────────────────────────────────────────────

def load_config() -> dict:
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH) as f:
            on_disk = json.load(f)
        merged = DEFAULT_CONFIG.copy()
        for k, v in on_disk.items():
            if isinstance(v, dict) and k in merged and isinstance(merged[k], dict):
                merged[k] = {**merged[k], **v}
            else:
                merged[k] = v
        return merged
    return DEFAULT_CONFIG.copy()


def save_config(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)


# ── system helpers ────────────────────────────────────────────────────────────

def get_daemon_pid() -> int | None:
    if PID_FILE.exists():
        try:
            pid = int(PID_FILE.read_text().strip())
            os.kill(pid, 0)
            return pid
        except (ValueError, ProcessLookupError, PermissionError):
            PID_FILE.unlink(missing_ok=True)
    return None


def _systemctl(*args: str) -> tuple[bool, str]:
    """Run `systemctl --user <args>`. Returns (ok, stderr-or-empty)."""
    try:
        r = subprocess.run(
            ["systemctl", "--user", *args, DAEMON_SERVICE],
            capture_output=True, text=True, timeout=10,
        )
        return r.returncode == 0, r.stderr.strip()
    except Exception as e:
        return False, str(e)


def _pactl_with_desc(kind: str) -> list[tuple[str, str]]:
    """Returns [(node_name, human_description), ...] via `pactl list <kind>`."""
    try:
        r = subprocess.run(["pactl", "list", kind], capture_output=True, text=True)
        result, name, desc = [], "", ""
        for raw in r.stdout.splitlines():
            line = raw.strip()
            if line.startswith("Name:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("Description:"):
                desc = line.split(":", 1)[1].strip()
                if name:
                    result.append((name, desc))
                name = desc = ""
        return result
    except Exception:
        return []


def get_pw_sinks_with_desc() -> list[tuple[str, str]]:
    return _pactl_with_desc("sinks")


def get_pw_sources_with_desc() -> list[tuple[str, str]]:
    return [(n, d) for n, d in _pactl_with_desc("sources") if not n.endswith(".monitor")]


def get_pw_sinks() -> list[str]:
    return [n for n, _ in get_pw_sinks_with_desc()]


def get_pw_sources() -> list[str]:
    return [n for n, _ in get_pw_sources_with_desc()]


def _pw_nodes_info() -> str:
    """Formatted text for the 'Show All Nodes' info dialog."""
    lines = ["SINKS", "─" * 64]
    for name, desc in get_pw_sinks_with_desc():
        lines += [f"  {desc}", f"    {name}", ""]
    lines += ["SOURCES", "─" * 64]
    for name, desc in get_pw_sources_with_desc():
        lines += [f"  {desc}", f"    {name}", ""]
    return "\n".join(lines)


def get_midi_ports() -> list[str]:
    try:
        r = subprocess.run(
            [str(VENV_PYTHON), "-c",
             "import mido; [print(p) for p in mido.get_input_names()]"],
            capture_output=True, text=True, timeout=5,
        )
        return [l for l in r.stdout.splitlines() if l.strip()]
    except Exception:
        return []


def get_running_apps() -> list[str]:
    """Return sorted unique app names from active PipeWire sink-input streams."""
    try:
        r = subprocess.run(
            ["pactl", "-f", "json", "list", "sink-inputs"],
            capture_output=True, text=True, timeout=3,
        )
        seen: set[str] = set()
        apps: list[str] = []
        for item in json.loads(r.stdout):
            props = item.get("properties", {})
            name = props.get("application.name", "").strip('"')
            binary = props.get("application.process.binary", "").strip('"')
            key = (name or binary).lower()
            if key and key not in seen:
                seen.add(key)
                apps.append(name or binary)
        return sorted(apps)
    except Exception:
        return []


def get_kb_devices() -> list[str]:
    by_id = Path("/dev/input/by-id")
    if not by_id.exists():
        return []
    # Include kbd, event-if* (Consumer Control), and event-mouse devices
    return sorted(
        str(p) for p in by_id.iterdir()
        if "kbd" in p.name or "event" in p.name
    )


def get_key_names() -> list[str]:
    """All valid evdev KEY_* names, for populating key-selection dropdowns."""
    try:
        import evdev.ecodes as ecodes
        names: set[str] = set()
        for code, val in ecodes.KEY.items():
            if not isinstance(code, int) or code > ecodes.KEY_MAX:
                continue
            if isinstance(val, (list, tuple)):
                names.update(v for v in val if isinstance(v, str))
            elif isinstance(val, str):
                names.add(val)
        return sorted(names)
    except Exception:
        return ["KEY_F13", "KEY_F14", "KEY_F15", "KEY_F16", "KEY_F17",
                "KEY_F18", "KEY_F19", "KEY_F20", "KEY_F21", "KEY_F22",
                "KEY_F23", "KEY_F24"]


# ── MIDI learn worker ─────────────────────────────────────────────────────────

_LEARN_SCRIPT = """\
import mido, sys
port = sys.argv[1]
try:
    with mido.open_input(port) as p:
        for msg in p:
            if msg.type == 'note_on' and msg.velocity > 0:
                print('note ' + str(msg.note))
                break
            elif msg.type == 'control_change':
                print('cc ' + str(msg.control))
                break
except Exception as e:
    print('error ' + str(e), file=sys.stderr)
"""


def _stop_worker_proc(thread: QThread, proc: "subprocess.Popen | None") -> None:
    """Terminate a worker's child process and wait for the thread to finish.

    Dropping the last reference to a still-running QThread aborts the whole
    app ("QThread: Destroyed while thread is still running"), so callers must
    not release the worker until this returns.
    """
    if proc and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass
    if not thread.wait(1500) and proc:
        try:
            proc.kill()
        except Exception:
            pass
        thread.wait(1500)


class LearnWorker(QThread):
    got_result = pyqtSignal(str, int)   # type ("note"/"cc"), number
    got_error  = pyqtSignal(str)

    def __init__(self, port_name: str):
        super().__init__()
        self.port_name = port_name
        self._proc: subprocess.Popen | None = None
        self._stopping = False

    def run(self):
        try:
            self._proc = subprocess.Popen(
                [str(VENV_PYTHON), "-c", _LEARN_SCRIPT, self.port_name],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            if self._stopping:          # cancelled before the process existed
                self._proc.terminate()
            out, err = self._proc.communicate(timeout=30)
            if out.strip():
                parts = out.strip().split()
                if len(parts) == 2:
                    self.got_result.emit(parts[0], int(parts[1]))
            elif err.strip():
                self.got_error.emit(err.strip())
        except subprocess.TimeoutExpired:
            self.got_error.emit("Timeout — no MIDI input received")
        except Exception as e:
            self.got_error.emit(str(e))

    def cancel(self):
        self._stopping = True
        _stop_worker_proc(self, self._proc)


class LearnDialog(QDialog):
    def __init__(self, port_name: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("MIDI Learn")
        self.setModal(True)
        self.resize(320, 120)
        self._worker: LearnWorker | None = None
        self._result = None

        layout = QVBoxLayout(self)
        self._label = QLabel(f"Listening on:\n{port_name}\n\nPress a key or turn a knob…")
        self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self._label)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        btns.rejected.connect(self._cancel)
        layout.addWidget(btns)

        if not VENV_PYTHON.exists():
            self._label.setText("⚠ venv not found:\n" + str(VENV_PYTHON))
            return

        self._worker = LearnWorker(port_name)
        self._worker.got_result.connect(self._on_result)
        self._worker.got_error.connect(self._on_error)
        self._worker.start()

    def _on_result(self, msg_type: str, value: int):
        self._result = (msg_type, value)
        self._label.setText(f"✓  Got {msg_type.upper()} {value}")
        QTimer.singleShot(600, self.accept)

    def _on_error(self, msg: str):
        self._label.setText(f"⚠ {msg}")

    def _cancel(self):
        self.reject()

    def reject(self):
        # Esc / Cancel / window close all land here — stop the worker first
        if self._worker:
            self._worker.cancel()
        super().reject()

    def closeEvent(self, event):
        if self._worker:
            self._worker.cancel()
        super().closeEvent(event)

    def result_value(self):
        return self._result


# ── MIDI Monitor worker ───────────────────────────────────────────────────────

_MONITOR_SCRIPT = """\
import mido, sys
port = sys.argv[1]
try:
    with mido.open_input(port) as p:
        for msg in p:
            if msg.type == 'note_on':
                print(f'NOTE ON   note={msg.note:3d}  vel={msg.velocity:3d}', flush=True)
            elif msg.type == 'note_off':
                print(f'NOTE OFF  note={msg.note:3d}', flush=True)
            elif msg.type == 'control_change':
                print(f'CC        ctrl={msg.control:3d}  val={msg.value:3d}', flush=True)
            else:
                print(str(msg), flush=True)
except Exception as e:
    print('error: ' + str(e), flush=True)
"""


class MonitorWorker(QThread):
    line_received = pyqtSignal(str)

    def __init__(self, port_name: str):
        super().__init__()
        self.port_name = port_name
        self._proc: subprocess.Popen | None = None
        self._stopping = False

    def run(self):
        try:
            self._proc = subprocess.Popen(
                [str(VENV_PYTHON), "-c", _MONITOR_SCRIPT, self.port_name],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            if self._stopping:          # stopped before the process existed
                self._proc.terminate()
            for line in self._proc.stdout:
                self.line_received.emit(line.rstrip())
        except Exception as e:
            self.line_received.emit(f"error: {e}")

    def stop(self):
        self._stopping = True
        _stop_worker_proc(self, self._proc)


# ── UI helpers ────────────────────────────────────────────────────────────────

def _combo(items: list[str], current: str = "", editable: bool = True) -> QComboBox:
    c = QComboBox()
    c.setEditable(editable)
    c.addItems(items)
    # long device paths must not dictate the window's minimum width
    c.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    c.setMinimumContentsLength(20)
    c.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    if current:
        c.setCurrentText(current)
    return c


def _refresh_btn(callback) -> QPushButton:
    b = QPushButton("↻")
    b.setFixedWidth(32)
    b.setToolTip("Refresh list")
    b.clicked.connect(callback)
    return b


# ── Status header ─────────────────────────────────────────────────────────────

class StatusBar(QWidget):
    start_clicked   = pyqtSignal()
    stop_clicked    = pyqtSignal()
    restart_clicked = pyqtSignal()

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self._state = QLabel()
        self._btn_start   = QPushButton("Start")
        self._btn_stop    = QPushButton("Stop")
        self._btn_restart = QPushButton("Restart")
        for btn, sig in [
            (self._btn_start,   self.start_clicked),
            (self._btn_stop,    self.stop_clicked),
            (self._btn_restart, self.restart_clicked),
        ]:
            btn.clicked.connect(sig)

        layout.addWidget(self._state)
        row = QHBoxLayout()
        row.setSpacing(6)
        for btn in (self._btn_start, self._btn_restart, self._btn_stop):
            row.addWidget(btn, 1)
        layout.addLayout(row)
        self.set_stopped()

    def _set(self, running: bool):
        color, word = (C["success"], "running") if running else (C["danger_txt"], "stopped")
        self._state.setText(f"<span style='color:{color}'>●</span>&nbsp; Daemon {word}")
        self._btn_start.setVisible(not running)
        self._btn_stop.setVisible(running)
        self._btn_restart.setVisible(running)

    def set_running(self):
        self._set(True)

    def set_stopped(self):
        self._set(False)


# ── Tab 1: Input ──────────────────────────────────────────────────────────────

class InputTab(QWidget):
    def __init__(self, cfg: dict):
        super().__init__()
        outer = QVBoxLayout(self)
        outer.setSpacing(10)

        # Mode
        mode_grp = QGroupBox("Listen to")
        mode_row = QHBoxLayout(mode_grp)
        self._rb_midi = QRadioButton("MIDI")
        self._rb_kb   = QRadioButton("Keyboard (evtest)")
        self._rb_both = QRadioButton("Both (simultaneous)")
        self._mode_bg = QButtonGroup()
        self._mode_bg.addButton(self._rb_midi, 0)
        self._mode_bg.addButton(self._rb_kb,   1)
        self._mode_bg.addButton(self._rb_both, 2)
        mode_row.addWidget(self._rb_midi)
        mode_row.addWidget(self._rb_kb)
        mode_row.addWidget(self._rb_both)
        mode_row.addStretch()
        outer.addWidget(mode_grp)

        # MIDI device
        midi_grp = QGroupBox("MIDI port")
        midi_form = QFormLayout(midi_grp)
        midi_row = QHBoxLayout()
        self._midi_combo = _combo([], cfg.get("midi_port", ""))
        midi_row.addWidget(self._midi_combo)
        midi_row.addWidget(_refresh_btn(self._refresh_midi))
        midi_form.addRow("Port:", midi_row)
        outer.addWidget(midi_grp)

        # Keyboard devices (multi-device list)
        kb_grp = QGroupBox("Keyboard devices")
        kb_vlay = QVBoxLayout(kb_grp)

        # List of active devices
        self._kb_list = QListWidget()
        self._kb_list.setToolTip(
            "All /dev/input devices the daemon will listen to.\n"
            "Add the main kbd device AND the Consumer Control device\n"
            "(event-if02) so volume keys are captured from both."
        )
        self._kb_list.setMaximumHeight(100)
        kb_vlay.addWidget(self._kb_list)

        # Add-device row
        add_row = QHBoxLayout()
        self._kb_combo = _combo([], "")
        self._kb_combo.setEditable(True)
        self._kb_combo.setToolTip("Select or type a /dev/input path to add")
        add_row.addWidget(self._kb_combo, 1)
        add_row.addWidget(_refresh_btn(self._refresh_kb))
        btn_add = QPushButton("Add")
        btn_add.setMinimumWidth(60)
        btn_add.clicked.connect(self._kb_add)
        add_row.addWidget(btn_add)
        btn_rm = QPushButton("Remove")
        btn_rm.setMinimumWidth(80)
        btn_rm.clicked.connect(self._kb_remove)
        add_row.addWidget(btn_rm)
        kb_vlay.addLayout(add_row)

        self._grab_cb = QCheckBox("Exclusive grab — daemon owns all keys from these devices")
        self._grab_cb.setChecked(cfg.get("keyboard_exclusive_grab", False))
        self._grab_cb.setToolTip(
            "Exclusive Grab + UInput Passthrough:\n"
            "• Handled keys (MIDI Mapping tab) → consumed by daemon only\n"
            "• All other keys → re-injected via a virtual device so apps\n"
            "  (Firefox, Discord, KDE…) still receive them normally\n\n"
            "Effect: VOLUMEUP/VOLUMEDOWN go only to your configured target,\n"
            "not the system default sink. F15 in Discord still works.\n\n"
            "Requires /dev/uinput access (you already have it via ACL).\n"
            "Safe on a dedicated macropad; avoid on your main keyboard."
        )
        kb_vlay.addWidget(self._grab_cb)
        outer.addWidget(kb_grp)

        # Startup delay
        delay_grp = QGroupBox("Startup delay")
        delay_form = QFormLayout(delay_grp)
        self._delay = QSpinBox()
        self._delay.setRange(0, 30)
        self._delay.setSuffix(" s")
        self._delay.setValue(cfg.get("startup_delay_s", 0))
        self._delay.setToolTip("Seconds to wait before initialising audio routes (useful for autostart)")
        delay_form.addRow("Delay:", self._delay)
        outer.addWidget(delay_grp)

        outer.addStretch()

        self._load(cfg)
        self._refresh_midi()
        self._refresh_kb()

    def _load(self, cfg: dict):
        mode = cfg.get("input_mode", "KEYBOARD")
        if mode == "MIDI":
            self._rb_midi.setChecked(True)
        elif mode == "BOTH":
            self._rb_both.setChecked(True)
        else:
            self._rb_kb.setChecked(True)
        self._midi_combo.setCurrentText(cfg.get("midi_port", ""))
        self._grab_cb.setChecked(cfg.get("keyboard_exclusive_grab", False))

        # Populate devices list: prefer keyboard_devices list, fall back to single keyboard_device
        self._kb_list.clear()
        devices: list[str] = list(cfg.get("keyboard_devices", []))
        legacy = cfg.get("keyboard_device", "")
        if not devices and legacy:
            devices = [legacy]
        for d in devices:
            self._kb_list.addItem(d)

    def _refresh_midi(self):
        cur = self._midi_combo.currentText()
        self._midi_combo.clear()
        self._midi_combo.addItems(get_midi_ports())
        if cur:
            self._midi_combo.setCurrentText(cur)
        else:
            self._midi_combo.setCurrentIndex(-1)   # unset: don't pick the first port

    def _refresh_kb(self):
        cur = self._kb_combo.currentText()
        self._kb_combo.clear()
        self._kb_combo.addItems(get_kb_devices())
        if cur:
            self._kb_combo.setCurrentText(cur)

    def _kb_add(self):
        path = self._kb_combo.currentText().strip()
        if not path:
            return
        existing = [self._kb_list.item(i).text() for i in range(self._kb_list.count())]
        if path not in existing:
            self._kb_list.addItem(path)

    def _kb_remove(self):
        for item in self._kb_list.selectedItems():
            self._kb_list.takeItem(self._kb_list.row(item))

    def apply_to(self, cfg: dict):
        if self._rb_midi.isChecked():
            cfg["input_mode"] = "MIDI"
        elif self._rb_both.isChecked():
            cfg["input_mode"] = "BOTH"
        else:
            cfg["input_mode"] = "KEYBOARD"
        cfg["midi_port"]               = self._midi_combo.currentText()
        cfg["keyboard_exclusive_grab"] = self._grab_cb.isChecked()
        cfg["startup_delay_s"]         = self._delay.value()

        devices = [self._kb_list.item(i).text() for i in range(self._kb_list.count())]
        cfg["keyboard_devices"] = devices
        # Keep legacy key in sync with the first entry for backward compat
        cfg["keyboard_device"] = devices[0] if devices else ""

    def current_midi_port(self) -> str:
        return self._midi_combo.currentText()


# ── Tab 2: Audio Nodes ────────────────────────────────────────────────────────

class AudioNodesTab(QWidget):
    def __init__(self, cfg: dict):
        super().__init__()
        outer = QVBoxLayout(self)
        outer.setSpacing(10)

        # Header row with "Show All Nodes" button
        hdr = QHBoxLayout()
        hdr.addStretch()
        btn_info = QPushButton("Show all nodes…")
        btn_info.setToolTip("List every available PipeWire sink and source with descriptions")
        btn_info.clicked.connect(self._show_info)
        hdr.addWidget(btn_info)

        nodes_grp = QGroupBox("Devices")
        form = QFormLayout(nodes_grp)
        self._combos: dict[str, QComboBox] = {}
        self._swap_cbs: dict[str, QCheckBox] = {}

        sinks_desc   = get_pw_sinks_with_desc()
        sources_desc = get_pw_sources_with_desc()

        channel_swap = cfg.get("channel_swap", {})

        for role, label, kind in NODE_ROLES:
            pairs = sources_desc if kind == "source" else sinks_desc
            current_node = cfg.get("nodes", {}).get(role, "")
            combo = self._make_node_combo(pairs, current_node)
            row = QHBoxLayout()
            row.addWidget(combo)
            row.addWidget(_refresh_btn(lambda _, c=combo, k=kind: self._refresh(c, k)))
            if role in _SWAPPABLE_ROLES:
                swap_cb = QCheckBox("Swap L/R")
                swap_cb.setToolTip(
                    "Swap left/right channels when a virt output (Main/AUX)\n"
                    "is routed to this node — fixes reversed-channel hardware\n"
                    "without touching the source audio."
                )
                swap_cb.setChecked(bool(channel_swap.get(role, False)))
                row.addWidget(swap_cb)
                self._swap_cbs[role] = swap_cb
            form.addRow(f"{label}:", row)
            self._combos[role] = combo

        outer.addWidget(nodes_grp)
        outer.addLayout(hdr)

        aux_grp = QGroupBox("AUX plays to, on start")
        aux_row = QHBoxLayout(aux_grp)
        self._rb_hp  = QRadioButton("Headphones")
        self._rb_spk = QRadioButton("Speakers")
        self._aux_bg = QButtonGroup()
        self._aux_bg.addButton(self._rb_hp,  0)
        self._aux_bg.addButton(self._rb_spk, 1)
        aux_row.addWidget(self._rb_hp)
        aux_row.addWidget(self._rb_spk)
        aux_row.addStretch()
        outer.addWidget(aux_grp)

        outer.addStretch()

        if cfg.get("aux_target") == "speakers":
            self._rb_spk.setChecked(True)
        else:
            self._rb_hp.setChecked(True)

    @staticmethod
    def _make_node_combo(pairs: list[tuple[str, str]], current_node: str) -> QComboBox:
        """Combo showing description, storing node_name as UserRole data."""
        combo = QComboBox()
        combo.setEditable(True)
        combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        for name, desc in pairs:
            combo.addItem(desc, name)
        # Select by node name
        found = False
        for i in range(combo.count()):
            if combo.itemData(i) == current_node:
                combo.setCurrentIndex(i)
                found = True
                break
        if not found and current_node:
            combo.addItem(current_node, current_node)
            combo.setCurrentIndex(combo.count() - 1)
        elif not found:
            combo.setCurrentIndex(-1)      # unset: don't silently pick the first device
        combo.lineEdit().setPlaceholderText("Not set — choose a device")
        # Keep tooltip updated to show the raw node name
        def _update_tip(idx, c=combo):
            c.setToolTip(c.itemData(idx) or c.currentText())
        combo.currentIndexChanged.connect(_update_tip)
        _update_tip(combo.currentIndex())
        return combo

    def _refresh(self, combo: QComboBox, kind: str):
        cur_data = combo.currentData() or combo.currentText()
        pairs = get_pw_sources_with_desc() if kind == "source" else get_pw_sinks_with_desc()
        combo.clear()
        for name, desc in pairs:
            combo.addItem(desc, name)
        # Re-select previous node
        for i in range(combo.count()):
            if combo.itemData(i) == cur_data:
                combo.setCurrentIndex(i)
                return
        if cur_data:
            combo.addItem(cur_data, cur_data)
            combo.setCurrentIndex(combo.count() - 1)
        else:
            combo.setCurrentIndex(-1)

    def _show_info(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("PipeWire Nodes")
        dlg.resize(620, 420)
        layout = QVBoxLayout(dlg)
        txt = QTextEdit()
        txt.setReadOnly(True)
        txt.setFont(QFont("monospace", 10))
        txt.setPlainText(_pw_nodes_info())
        layout.addWidget(txt)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        btns.rejected.connect(dlg.accept)
        layout.addWidget(btns)
        dlg.exec()

    def apply_to(self, cfg: dict):
        cfg.setdefault("nodes", {})
        for role, _, _ in NODE_ROLES:
            combo = self._combos[role]
            cfg["nodes"][role] = combo.currentData() or combo.currentText()
        cfg["aux_target"] = "speakers" if self._rb_spk.isChecked() else "headphones"

        swap = cfg.setdefault("channel_swap", {})
        for role, cb in self._swap_cbs.items():
            swap[role] = cb.isChecked()


# ── shared sink/role combo builder ───────────────────────────────────────────

def _make_target_combo(sinks_desc: list[tuple[str, str]], current: str) -> QComboBox:
    """Combo showing role items first, then all real sinks. Stores node name as data."""
    combo = QComboBox()
    combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    for role, display in VOL_ROLE_ITEMS:
        combo.addItem(display, role)
    combo.insertSeparator(len(VOL_ROLE_ITEMS))
    for name, desc in sinks_desc:
        combo.addItem(desc, name)
    for i in range(combo.count()):
        if combo.itemData(i) == current:
            combo.setCurrentIndex(i)
            return combo
    if current:
        combo.addItem(current, current)
        combo.setCurrentIndex(combo.count() - 1)
    return combo


# ── Keyboard Volume Table ─────────────────────────────────────────────────────

class KeyVolTable(QWidget):
    """Dynamic table for keyboard volume step entries.

    Each row: Key Up | Key Down | Target Sink | Step %
    Entries survive using role names ("headphones") or raw node names.
    """

    HEADERS = ["Key Up", "Key Down", "Target Sink / Role", "Step %"]

    def __init__(self, sinks_desc: list[tuple[str, str]], entries: list[dict]):
        super().__init__()
        self._sinks_desc = sinks_desc

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)

        note = QLabel(
            "Keys are matched by evdev name (e.g. KEY_VOLUMEUP, KEY_F13).\n"
            "Hold a key to ramp volume continuously (key-repeat).\n"
            "Tip: use F-keys to avoid conflicting with the system volume handler."
        )
        note.setProperty("class", "hint")
        outer.addWidget(note)

        btn_row = QHBoxLayout()
        btn_add = QPushButton("+ Add Row")
        btn_rem = QPushButton("− Remove Row")
        btn_add.clicked.connect(lambda: self._add_row())
        btn_rem.clicked.connect(self._remove_row)
        btn_row.addWidget(btn_add)
        btn_row.addWidget(btn_rem)
        btn_row.addStretch()
        outer.addLayout(btn_row)

        self._tbl = QTableWidget(0, 4)
        self._tbl.setHorizontalHeaderLabels(self.HEADERS)
        hdr = self._tbl.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self._tbl.setColumnWidth(3, 70)
        self._tbl.verticalHeader().setVisible(False)
        self._tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._tbl.setMaximumHeight(160)
        outer.addWidget(self._tbl)

        for entry in entries:
            self._add_row(entry)

    def _add_row(self, entry: dict | None = None):
        entry = entry or {}
        row = self._tbl.rowCount()
        self._tbl.insertRow(row)

        ku = QLineEdit(entry.get("key_up", ""))
        ku.setPlaceholderText("KEY_VOLUMEUP")
        self._tbl.setCellWidget(row, 0, ku)

        kd = QLineEdit(entry.get("key_down", ""))
        kd.setPlaceholderText("KEY_VOLUMEDOWN")
        self._tbl.setCellWidget(row, 1, kd)

        combo = _make_target_combo(self._sinks_desc, entry.get("target_node", "headphones"))
        self._tbl.setCellWidget(row, 2, combo)

        spin = QSpinBox()
        spin.setRange(1, 20)
        spin.setSuffix("%")
        spin.setValue(int(entry.get("step", 5)))
        self._tbl.setCellWidget(row, 3, spin)

    def _remove_row(self):
        row = self._tbl.currentRow()
        if row >= 0:
            self._tbl.removeRow(row)

    def to_list(self) -> list[dict]:
        result = []
        for row in range(self._tbl.rowCount()):
            ku     = self._tbl.cellWidget(row, 0).text().strip()
            kd     = self._tbl.cellWidget(row, 1).text().strip()
            combo  = self._tbl.cellWidget(row, 2)
            target = combo.currentData() or combo.currentText()
            step   = self._tbl.cellWidget(row, 3).value()
            if ku or kd:
                result.append({"key_up": ku, "key_down": kd, "target_node": target, "step": step})
        return result


# ── App picker dialog ─────────────────────────────────────────────────────────

class AppPickerDialog(QDialog):
    def __init__(self, current: list[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Select Apps")
        self.setMinimumWidth(320)
        lay = QVBoxLayout(self)

        lay.addWidget(QLabel("Running sink-input streams:"))

        self._checks: list[QCheckBox] = []
        running = get_running_apps()
        # Also show any currently-saved apps that aren't running
        all_apps = sorted({*running, *current})
        for app in all_apps:
            cb = QCheckBox(app)
            cb.setChecked(app in current)
            self._checks.append(cb)
            lay.addWidget(cb)

        if not all_apps:
            lay.addWidget(QLabel("(no apps playing right now — type names manually)"))

        lay.addWidget(QLabel("Custom app name:"))
        self._custom = QLineEdit()
        self._custom.setPlaceholderText("e.g. mpv")
        btn_add = QPushButton("Add")
        btn_add.clicked.connect(self._add_custom)
        row = QHBoxLayout()
        row.addWidget(self._custom)
        row.addWidget(btn_add)
        lay.addLayout(row)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)

    def _add_custom(self):
        name = self._custom.text().strip()
        if not name:
            return
        for cb in self._checks:
            if cb.text().lower() == name.lower():
                cb.setChecked(True)
                self._custom.clear()
                return
        cb = QCheckBox(name)
        cb.setChecked(True)
        self._checks.append(cb)
        # Insert before the custom-entry row (before the last 3 widgets: label, row, buttons)
        lay = self.layout()
        lay.insertWidget(lay.count() - 3, cb)
        self._custom.clear()

    def selected(self) -> list[str]:
        return [cb.text() for cb in self._checks if cb.isChecked()]


# ── App Volume Table ──────────────────────────────────────────────────────────

class AppVolTable(QWidget):
    """Dynamic table: each row = one CC slider → list of target apps."""

    def __init__(self, entries: list[dict]):
        super().__init__()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)

        note = QLabel(
            "Each row maps a CC knob to the volume of one or more apps.\n"
            "App names are matched against application.name or process binary."
        )
        note.setProperty("class", "hint")
        outer.addWidget(note)

        btn_row = QHBoxLayout()
        btn_add = QPushButton("+ Add Row")
        btn_rem = QPushButton("− Remove Row")
        btn_add.clicked.connect(lambda: self._add_row())
        btn_rem.clicked.connect(self._remove_row)
        btn_row.addWidget(btn_add)
        btn_row.addWidget(btn_rem)
        btn_row.addStretch()
        outer.addLayout(btn_row)

        self._tbl = QTableWidget(0, 3)
        self._tbl.setHorizontalHeaderLabels(["CC #", "Apps", ""])
        hdr = self._tbl.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self._tbl.setColumnWidth(0, 60)
        self._tbl.setColumnWidth(2, 60)
        self._tbl.verticalHeader().setVisible(False)
        self._tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._tbl.setMaximumHeight(180)
        outer.addWidget(self._tbl)

        for entry in entries:
            self._add_row(entry)

    def _add_row(self, entry: dict | None = None):
        entry = entry or {}
        row = self._tbl.rowCount()
        self._tbl.insertRow(row)

        spin = QSpinBox()
        spin.setRange(0, 127)
        spin.setValue(int(entry.get("cc", 0)))
        self._tbl.setCellWidget(row, 0, spin)

        apps: list[str] = entry.get("apps", [])
        edit = QLineEdit(", ".join(apps))
        edit.setPlaceholderText("firefox, discord, …")
        self._tbl.setCellWidget(row, 1, edit)

        btn = QPushButton("Pick…")
        btn.clicked.connect(lambda _, r=row: self._pick_apps(r))
        self._tbl.setCellWidget(row, 2, btn)

    def _remove_row(self):
        row = self._tbl.currentRow()
        if row >= 0:
            self._tbl.removeRow(row)

    def _pick_apps(self, row: int):
        edit: QLineEdit = self._tbl.cellWidget(row, 1)
        current = [a.strip() for a in edit.text().split(",") if a.strip()]
        dlg = AppPickerDialog(current, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            edit.setText(", ".join(dlg.selected()))

    def to_list(self) -> list[dict]:
        result = []
        for row in range(self._tbl.rowCount()):
            cc   = self._tbl.cellWidget(row, 0).value()
            text = self._tbl.cellWidget(row, 1).text()
            apps = [a.strip() for a in text.split(",") if a.strip()]
            if apps:
                result.append({"cc": cc, "apps": apps})
        return result


# ── Custom MIDI → Keyboard Key table ──────────────────────────────────────────

class MidiKeyTable(QWidget):
    """Dynamic table: each row = one MIDI note → one emitted keyboard key.

    Lets a MIDI note trigger an arbitrary key (e.g. a media key or Fn key)
    instead of one of the fixed built-in actions. The key is always chosen
    from a dropdown of real evdev key names — never freely typed.
    """

    HEADERS = ["Note #", "Keyboard Key", ""]

    def __init__(self, entries: list[dict], get_port_cb):
        super().__init__()
        self._get_port = get_port_cb
        self._key_names = get_key_names()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)

        note = QLabel(
            "Map any MIDI note to a keyboard key tap — useful for triggering\n"
            "shortcuts bound to Fn/media keys elsewhere on your system.\n"
            "Select a row's key from the dropdown (type to jump/search)."
        )
        note.setProperty("class", "hint")
        outer.addWidget(note)

        btn_row = QHBoxLayout()
        btn_add = QPushButton("+ Add Row")
        btn_rem = QPushButton("− Remove Row")
        btn_add.clicked.connect(lambda: self._add_row())
        btn_rem.clicked.connect(self._remove_row)
        btn_row.addWidget(btn_add)
        btn_row.addWidget(btn_rem)
        btn_row.addStretch()
        outer.addLayout(btn_row)

        self._tbl = QTableWidget(0, 3)
        self._tbl.setHorizontalHeaderLabels(self.HEADERS)
        hdr = self._tbl.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self._tbl.setColumnWidth(0, 70)
        self._tbl.setColumnWidth(2, 90)
        self._tbl.verticalHeader().setVisible(False)
        self._tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        outer.addWidget(self._tbl)

        for entry in entries:
            self._add_row(entry)

    def _add_row(self, entry: dict | None = None):
        entry = entry or {}
        row = self._tbl.rowCount()
        self._tbl.insertRow(row)

        spin = QSpinBox()
        spin.setRange(0, 127)
        spin.setValue(int(entry.get("note", 0)))
        self._tbl.setCellWidget(row, 0, spin)

        combo = QComboBox()
        combo.addItems(self._key_names)
        key = entry.get("key", "")
        idx = combo.findText(key)
        combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._tbl.setCellWidget(row, 1, combo)

        btn = QPushButton("Learn")
        btn.setToolTip("Press a key on your MIDI device to fill the note number")
        btn.clicked.connect(lambda _, r=row: self._learn(r))
        self._tbl.setCellWidget(row, 2, btn)

    def _remove_row(self):
        row = self._tbl.currentRow()
        if row >= 0:
            self._tbl.removeRow(row)

    def _learn(self, row: int):
        port = self._get_port()
        if not port:
            QMessageBox.warning(self, "Learn", "No MIDI port configured (Input tab).")
            return
        dlg = LearnDialog(port, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_value():
            msg_type, value = dlg.result_value()
            if msg_type != "note":
                QMessageBox.information(self, "Learn", "That was a CC message — send a Note On instead.")
                return
            spin: QSpinBox = self._tbl.cellWidget(row, 0)
            spin.setValue(value)

    def to_list(self) -> list[dict]:
        result = []
        for row in range(self._tbl.rowCount()):
            note  = self._tbl.cellWidget(row, 0).value()
            key   = self._tbl.cellWidget(row, 1).currentText()
            if key:
                result.append({"note": note, "key": key})
        return result


# ── Tab 3: MIDI Mapping ───────────────────────────────────────────────────────

class MappingTab(QWidget):
    def __init__(self, cfg: dict):
        super().__init__()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self._cfg = cfg

        midi_map = cfg.get("midi_map", {})

        inner_tabs = QTabWidget()
        outer.addWidget(inner_tabs)

        # ── Sub-tab: Note actions ─────────────────────────────────────────────
        note_tab = QWidget()
        note_vbox = QVBoxLayout(note_tab)

        self._note_tbl = QTableWidget(len(MIDI_NOTE_ACTIONS), 2)
        self._note_tbl.setHorizontalHeaderLabels(["Action", "Note #  (0–127, — = off)"])
        nh = self._note_tbl.horizontalHeader()
        nh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        nh.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self._note_tbl.setColumnWidth(1, 160)
        self._note_tbl.verticalHeader().setVisible(False)
        self._note_tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._note_tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)

        self._note_spins: dict[str, QSpinBox] = {}
        for row, (key, label) in enumerate(MIDI_NOTE_ACTIONS):
            item = QTableWidgetItem(label)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._note_tbl.setItem(row, 0, item)
            spin = QSpinBox()
            spin.setRange(-1, 127)
            spin.setSpecialValueText("—")
            spin.setValue(midi_map.get(key, {}).get("value", -1))
            self._note_tbl.setCellWidget(row, 1, spin)
            self._note_spins[key] = spin

        note_vbox.addWidget(self._note_tbl)

        # Learn button row
        learn_row = QHBoxLayout()
        self._learn_label = QLabel("Select a row, then click Learn to capture from device.")
        self._learn_label.setProperty("class", "hint")
        btn_learn = QPushButton("Learn note")
        btn_learn.setToolTip("Press a key on your device to fill the selected note number")
        btn_learn.clicked.connect(self._do_learn)
        learn_row.addWidget(self._learn_label)
        learn_row.addStretch()
        learn_row.addWidget(btn_learn)
        note_vbox.addLayout(learn_row)

        self._note_tbl.currentCellChanged.connect(self._on_note_row_change)
        inner_tabs.addTab(note_tab, "Note Actions")

        # ── Sub-tab: CC / Volume ──────────────────────────────────────────────
        cc_tab = QWidget()
        cc_vbox = QVBoxLayout(cc_tab)

        self._cc_tbl = QTableWidget(len(MIDI_CC_ACTIONS), 3)
        self._cc_tbl.setHorizontalHeaderLabels(["Action", "CC #  (0–127)", "Target Sink / Source"])
        ch = self._cc_tbl.horizontalHeader()
        ch.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        ch.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        ch.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self._cc_tbl.setColumnWidth(1, 100)
        self._cc_tbl.verticalHeader().setVisible(False)
        self._cc_tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)

        self._cc_spins: dict[str, QSpinBox]   = {}
        self._cc_combos: dict[str, QComboBox] = {}

        sinks_desc = get_pw_sinks_with_desc()

        for row, (key, label) in enumerate(MIDI_CC_ACTIONS):
            item = QTableWidgetItem(label)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._cc_tbl.setItem(row, 0, item)

            spin = QSpinBox()
            spin.setRange(-1, 127)
            spin.setSpecialValueText("—")
            spin.setValue(midi_map.get(key, {}).get("value", -1))
            self._cc_tbl.setCellWidget(row, 1, spin)
            self._cc_spins[key] = spin

            combo = _make_target_combo(sinks_desc, midi_map.get(key, {}).get("target_node", ""))
            self._cc_tbl.setCellWidget(row, 2, combo)
            self._cc_combos[key] = combo

        # Learn CC button
        cc_learn_row = QHBoxLayout()
        self._cc_learn_label = QLabel("Select a CC row, then click Learn to capture CC number.")
        self._cc_learn_label.setProperty("class", "hint")
        btn_cc_learn = QPushButton("Learn CC")
        btn_cc_learn.clicked.connect(self._do_cc_learn)
        cc_learn_row.addWidget(self._cc_learn_label)
        cc_learn_row.addStretch()
        cc_learn_row.addWidget(btn_cc_learn)
        cc_vbox.addWidget(self._cc_tbl)
        cc_vbox.addLayout(cc_learn_row)

        self._cc_tbl.currentCellChanged.connect(self._on_cc_row_change)
        inner_tabs.addTab(cc_tab, "CC / Volume")

        # ── Sub-tab: App Volume ───────────────────────────────────────────────
        av_tab = QWidget()
        av_vbox = QVBoxLayout(av_tab)
        self._av_table = AppVolTable(cfg.get("app_vol_map", []))
        av_vbox.addWidget(self._av_table)
        inner_tabs.addTab(av_tab, "App Volume")

        # ── Sub-tab: Custom Keys ──────────────────────────────────────────────
        key_tab = QWidget()
        key_vbox = QVBoxLayout(key_tab)
        self._key_table = MidiKeyTable(
            cfg.get("midi_key_map", []),
            lambda: self._cfg.get("midi_port", ""),
        )
        key_vbox.addWidget(self._key_table)
        inner_tabs.addTab(key_tab, "Custom Keys")


    def refresh_cc_targets(self):
        sinks_desc = get_pw_sinks_with_desc()
        for key, combo in self._cc_combos.items():
            cur = combo.currentData() or combo.currentText()
            combo.clear()
            for role, display in VOL_ROLE_ITEMS:
                combo.addItem(display, role)
            combo.insertSeparator(len(VOL_ROLE_ITEMS))
            for name, desc in sinks_desc:
                combo.addItem(desc, name)
            for i in range(combo.count()):
                if combo.itemData(i) == cur:
                    combo.setCurrentIndex(i)
                    break

    # ── row selection ─────────────────────────────────────────────────────────

    def _on_note_row_change(self, row, *_):
        if 0 <= row < len(MIDI_NOTE_ACTIONS):
            self._learn_label.setText(f"Ready to learn: {MIDI_NOTE_ACTIONS[row][1]}")
        else:
            self._learn_label.setText("Select a row, then click Learn.")

    def _on_cc_row_change(self, row, *_):
        if 0 <= row < len(MIDI_CC_ACTIONS):
            self._cc_learn_label.setText(f"Ready to learn CC: {MIDI_CC_ACTIONS[row][1]}")
        else:
            self._cc_learn_label.setText("Select a CC row, then click Learn.")

    # ── MIDI learn ────────────────────────────────────────────────────────────

    def _do_learn(self):
        row = self._note_tbl.currentRow()
        if row < 0:
            QMessageBox.information(self, "Learn", "Select a note row first.")
            return
        self._run_learn(lambda v: self._note_spins[MIDI_NOTE_ACTIONS[row][0]].setValue(v),
                        lambda v: self._learn_label.setText(f"✓ {MIDI_NOTE_ACTIONS[row][1]} → {v}"))

    def _do_cc_learn(self):
        row = self._cc_tbl.currentRow()
        if row < 0:
            QMessageBox.information(self, "Learn", "Select a CC row first.")
            return
        self._run_learn(lambda v: self._cc_spins[MIDI_CC_ACTIONS[row][0]].setValue(v),
                        lambda v: self._cc_learn_label.setText(f"✓ {MIDI_CC_ACTIONS[row][1]} → CC {v}"))

    def _run_learn(self, on_value, on_label):
        port = self._cfg.get("midi_port", "")
        if not port:
            QMessageBox.warning(self, "Learn", "No MIDI port configured (Input tab).")
            return
        dlg = LearnDialog(port, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_value():
            _, value = dlg.result_value()
            on_value(value)
            on_label(value)

    # ── apply ─────────────────────────────────────────────────────────────────

    def apply_to(self, cfg: dict):
        midi_map = cfg.setdefault("midi_map", {})

        for key, _ in MIDI_NOTE_ACTIONS:
            orig = midi_map.get(key, DEFAULT_CONFIG["midi_map"].get(key, {}))
            midi_map[key] = {"type": orig.get("type", "note"), "value": self._note_spins[key].value()}

        for key, _ in MIDI_CC_ACTIONS:
            orig    = midi_map.get(key, DEFAULT_CONFIG["midi_map"].get(key, {}))
            combo   = self._cc_combos[key]
            target  = combo.currentData() or combo.currentText()
            midi_map[key] = {
                "type":        orig.get("type", "cc"),
                "value":       self._cc_spins[key].value(),
                "target_node": target,
            }

        cfg["app_vol_map"] = self._av_table.to_list()
        cfg["midi_key_map"] = self._key_table.to_list()


# ── Tab 4: Keyboard Mapping ───────────────────────────────────────────────────

class KeyboardMappingTab(QWidget):
    def __init__(self, cfg: dict):
        super().__init__()
        outer = QVBoxLayout(self)
        outer.setSpacing(10)

        sinks_desc = get_pw_sinks_with_desc()
        key_map = cfg.get("key_map", {})

        # ── Key → Action bindings ─────────────────────────────────────────────
        bind_grp = QGroupBox("Key bindings")
        bind_vbox = QVBoxLayout(bind_grp)

        self._kb_tbl = QTableWidget(len(KB_ACTIONS), 2)
        self._kb_tbl.setHorizontalHeaderLabels(["Action", "Key Code"])
        hdr = self._kb_tbl.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self._kb_tbl.verticalHeader().setVisible(False)

        self._kb_edits: dict[str, QLineEdit] = {}
        for row, (key, label) in enumerate(KB_ACTIONS):
            item = QTableWidgetItem(label)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._kb_tbl.setItem(row, 0, item)
            edit = QLineEdit(key_map.get(key, ""))
            edit.setPlaceholderText("KEY_Fxx  or empty to disable")
            self._kb_tbl.setCellWidget(row, 1, edit)
            self._kb_edits[key] = edit

        bind_vbox.addWidget(self._kb_tbl)
        outer.addWidget(bind_grp)

        # ── Keyboard Volume Controls ──────────────────────────────────────────
        kv_grp = QGroupBox("Volume keys")
        kv_vbox = QVBoxLayout(kv_grp)
        self._kv_table = KeyVolTable(sinks_desc, cfg.get("key_vol", []))
        kv_vbox.addWidget(self._kv_table)
        outer.addWidget(kv_grp)

        outer.addStretch()

    def apply_to(self, cfg: dict):
        key_map = cfg.setdefault("key_map", {})
        for key, _ in KB_ACTIONS:
            key_map[key] = self._kb_edits[key].text().strip()
        cfg["key_vol"] = self._kv_table.to_list()


# ── Tab 5: Settings ───────────────────────────────────────────────────────────

class SettingsTab(QWidget):
    def __init__(self, cfg: dict):
        super().__init__()
        outer = QVBoxLayout(self)
        outer.setSpacing(10)
        sm = cfg.get("smoothing", {})

        smooth_grp = QGroupBox("Volume smoothing")
        smooth_form = QFormLayout(smooth_grp)

        self._deadzone = QSpinBox()
        self._deadzone.setRange(0, 30)
        self._deadzone.setValue(sm.get("cc_deadzone", 2))
        self._deadzone.setToolTip("Minimum CC change to trigger a volume update")
        smooth_form.addRow("CC Deadzone:", self._deadzone)

        self._interval = QSpinBox()
        self._interval.setRange(0, 1000)
        self._interval.setSuffix(" ms")
        self._interval.setValue(sm.get("apply_interval_ms", 60))
        self._interval.setToolTip("Minimum time between pactl volume calls")
        smooth_form.addRow("Apply Interval:", self._interval)

        self._vol_step = QSpinBox()
        self._vol_step.setRange(1, 20)
        self._vol_step.setSuffix(" %")
        self._vol_step.setValue(sm.get("vol_step", 2))
        self._vol_step.setToolTip("Volume is rounded to this step size")
        smooth_form.addRow("Volume Step:", self._vol_step)

        outer.addWidget(smooth_grp)

        osd_grp = QGroupBox("On-screen messages")
        osd_form = QFormLayout(osd_grp)
        self._osd_ms = QSpinBox()
        self._osd_ms.setRange(100, 10000)
        self._osd_ms.setSuffix(" ms")
        self._osd_ms.setValue(cfg.get("osd_timeout_ms", 900))
        osd_form.addRow("Display Duration:", self._osd_ms)
        outer.addWidget(osd_grp)

        state_grp = QGroupBox("State file")
        state_form = QFormLayout(state_grp)
        self._state_file = QLineEdit(cfg.get("state_file", "~/.cache/aux-target"))
        self._state_file.setToolTip("Persists last AUX target across daemon restarts")
        state_form.addRow("AUX State File:", self._state_file)
        outer.addWidget(state_grp)

        outer.addStretch()

    def apply_to(self, cfg: dict):
        cfg.setdefault("smoothing", {}).update({
            "cc_deadzone":       self._deadzone.value(),
            "apply_interval_ms": self._interval.value(),
            "vol_step":          self._vol_step.value(),
        })
        cfg["osd_timeout_ms"] = self._osd_ms.value()
        cfg["state_file"]     = self._state_file.text()


# ── AUX target (shared by Controls + Mixer tabs) ──────────────────────────────

def set_aux_target(cfg: dict, target: str) -> None:
    """Write the AUX target state file and tell the daemon (SIGUSR1) to relink."""
    state_file = Path(cfg.get("state_file", "~/.cache/aux-target")).expanduser()
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(target)
    except Exception:
        pass
    pid = get_daemon_pid()
    if pid:
        try:
            os.kill(pid, signal.SIGUSR1)
        except Exception:
            pass


# ── Tab: Live Controls ────────────────────────────────────────────────────────

_STATE_BTN = ("QPushButton {{ background:{bg}; color:{fg}; border:1px solid {bd}; border-radius:5px; }}"
              "QPushButton:hover {{ background:{hov}; }}")

class LiveControlTab(QWidget):
    """Toggle buttons that reflect and control real PipeWire mute state."""

    _MUTE_ACTIONS = [
        ("mic_mute",  "Microphone",  "source", "mic"),
        ("hp_mute",   "Headphones",  "sink",   "headphones"),
        ("spk_mute",  "Speakers",    "sink",   "speakers"),
    ]

    def __init__(self, cfg: dict):
        super().__init__()
        self._cfg = cfg

        outer = QVBoxLayout(self)
        outer.setSpacing(14)
        outer.setContentsMargins(0, 0, 0, 0)

        # ── Mute toggles ──────────────────────────────────────────────────────
        mute_grp = QGroupBox("Mute")
        mute_row = QHBoxLayout(mute_grp)
        mute_row.setSpacing(12)
        mute_row.setContentsMargins(0, 12, 0, 12)

        self._mute_btns: dict[str, tuple[QPushButton, str, str, str]] = {}
        for key, label, kind, role in self._MUTE_ACTIONS:
            col = QVBoxLayout()
            col.setSpacing(4)
            col.setAlignment(Qt.AlignmentFlag.AlignCenter)

            name_lbl = QLabel(label)
            name_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            f = QFont(); f.setBold(True); f.setPointSize(10)
            name_lbl.setFont(f)
            col.addWidget(name_lbl)

            btn = QPushButton("—")
            btn.setCheckable(True)
            btn.setMinimumSize(120, 52)
            f2 = QFont(); f2.setPointSize(10); f2.setBold(True)
            btn.setFont(f2)
            btn.clicked.connect(lambda _checked, k=kind, r=role: self._toggle_mute(k, r))
            self._mute_btns[key] = (btn, kind, role, label)
            col.addWidget(btn)

            mute_row.addLayout(col)

        mute_row.addStretch()
        outer.addWidget(mute_grp)

        # ── AUX switch ────────────────────────────────────────────────────────
        aux_grp = QGroupBox("AUX plays to")
        aux_row = QHBoxLayout(aux_grp)
        aux_row.setContentsMargins(0, 12, 0, 12)
        aux_row.setSpacing(10)

        aux_row.addWidget(QLabel("Current:"))
        self._aux_lbl = QLabel("—")
        f3 = QFont(); f3.setBold(True); f3.setPointSize(10)
        self._aux_lbl.setFont(f3)
        aux_row.addWidget(self._aux_lbl)
        aux_row.addStretch()

        self._btn_aux_hp  = QPushButton("Headphones")
        self._btn_aux_spk = QPushButton("Speakers")
        for b in (self._btn_aux_hp, self._btn_aux_spk):
            b.setCheckable(True)
            b.setMinimumWidth(130)
        self._btn_aux_hp.clicked.connect(lambda: self._set_aux("headphones"))
        self._btn_aux_spk.clicked.connect(lambda: self._set_aux("speakers"))
        aux_row.addWidget(self._btn_aux_hp)
        aux_row.addWidget(self._btn_aux_spk)
        outer.addWidget(aux_grp)

        outer.addStretch()

        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(500)
        self.refresh()

    def update_cfg(self, cfg: dict):
        self._cfg = cfg
        self.refresh()

    def refresh(self):
        nodes = self._cfg.get("nodes", {})
        for key, (btn, kind, role, label) in self._mute_btns.items():
            node = nodes.get(role, "")
            if not node:
                btn.setEnabled(False)
                btn.setText("not configured")
                btn.setStyleSheet("")
                continue
            btn.setEnabled(True)
            btn.setToolTip(node)
            muted = self._get_mute(kind, node)
            btn.setChecked(muted)
            if muted:
                btn.setText("Muted")
                btn.setStyleSheet(_STATE_BTN.format(bg=C["danger_bg"], fg=C["danger_fg"], bd=C["danger"], hov=C["danger_hov"]))
            else:
                btn.setText("Live")
                btn.setStyleSheet(_STATE_BTN.format(bg=C["success_bg"], fg=C["success_fg"], bd=C["success"], hov=C["success_hov"]))

        # AUX state
        state_file = Path(self._cfg.get("state_file", "~/.cache/aux-target")).expanduser()
        aux = "headphones"
        try:
            if state_file.exists():
                aux = state_file.read_text().strip() or "headphones"
        except Exception:
            pass
        self._aux_lbl.setText(aux.capitalize())
        self._btn_aux_hp.setChecked(aux == "headphones")
        self._btn_aux_spk.setChecked(aux == "speakers")

    @staticmethod
    def _get_mute(kind: str, node: str) -> bool:
        cmd = "get-source-mute" if kind == "source" else "get-sink-mute"
        try:
            r = subprocess.run(
                ["pactl", cmd, node],
                capture_output=True, text=True, timeout=1)
            return "yes" in r.stdout.lower()
        except Exception:
            return False

    def _toggle_mute(self, kind: str, role: str):
        node = self._cfg.get("nodes", {}).get(role, "")
        if not node:
            return
        cmd = "set-source-mute" if kind == "source" else "set-sink-mute"
        subprocess.Popen(
            ["pactl", cmd, node, "toggle"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        QTimer.singleShot(120, self.refresh)

    def _set_aux(self, target: str):
        set_aux_target(self._cfg, target)
        QTimer.singleShot(120, self.refresh)

    def stop(self):
        self._timer.stop()


# ── Tab: Mixer (Voicemeeter-style strips + bus EQ) ────────────────────────────

METER_CLIENT = "midi-mixer-meter"
METER_FLOOR_DB = -60.0


def _pactl_json(*what: str) -> list:
    try:
        r = subprocess.run(["pactl", "-f", "json", "list", *what],
                           capture_output=True, text=True, timeout=2)
        return json.loads(r.stdout or "[]")
    except Exception:
        return []


def _default_source() -> str:
    try:
        return subprocess.run(["pactl", "get-default-source"], capture_output=True,
                              text=True, timeout=2).stdout.strip()
    except Exception:
        return ""


def _vol_pct(entry: dict) -> int:
    chans = entry.get("volume", {}).values()
    vals = [int(c.get("value_percent", "0%").rstrip("%")) for c in chans]
    return max(vals) if vals else 0


class PaPoller(QThread):
    """Polls sinks / sources / sink-inputs off the GUI thread."""
    updated = pyqtSignal(dict)

    def __init__(self, interval_s: float = 0.4):
        super().__init__()
        self._interval = interval_s
        self._running = True

    def run(self):
        while self._running:
            self.updated.emit({
                "sinks":       _pactl_json("sinks"),
                "sources":     _pactl_json("sources"),
                "sink_inputs": _pactl_json("sink-inputs"),
                "default_source": _default_source(),
            })
            self.msleep(int(self._interval * 1000))

    def stop(self):
        self._running = False
        self.wait(2000)


class MeterSource(QObject):
    """parec subprocess reporting stereo peak levels (linear, 0..1+).

    Uses a low capture rate — meters only need the envelope, and it keeps the
    Python-side sample scan cheap.
    """
    levels = pyqtSignal(float, float)
    stopped = pyqtSignal()

    def __init__(self, args: list[str], parent=None):
        super().__init__(parent)
        self._args = args
        self._buf = b""
        self._proc = QProcess(self)
        self._proc.readyReadStandardOutput.connect(self._read)

    def start(self):
        if self._proc.state() != QProcess.ProcessState.NotRunning:
            return
        self._proc.start("parec", [
            "--raw", "--format=float32le", "--channels=2", "--rate=24000",
            "--latency-msec=40", f"--client-name={METER_CLIENT}",
            "--property=node.dont-reconnect=true", *self._args])

    def stop(self):
        if self._proc.state() != QProcess.ProcessState.NotRunning:
            self._proc.kill()
            self._proc.waitForFinished(500)
        self._buf = b""
        self.stopped.emit()

    def _read(self):
        data = self._buf + bytes(self._proc.readAllStandardOutput())
        usable = len(data) - len(data) % 8          # whole stereo float frames
        self._buf = data[usable:]
        if not usable:
            return
        a = array("f", data[:usable])
        l, r = a[0::2], a[1::2]
        self.levels.emit(max(max(l), -min(l)), max(max(r), -min(r)))


METER_SCALE = (0, -6, -12, -24, -40)

# Every strip uses the same fixed grid so faders/meters line up across the
# whole panel regardless of how many buttons a strip has.
STRIP_W   = 116
ROW_H     = 26          # button rows, value label, mute
ROWS      = 2           # reserved button rows per strip (empty ones stay blank)
BAND_H    = 66          # patch-cable band above the strips

_C = C

_BTN = (
    "QPushButton {{ background:{raised}; color:{text}; border:1px solid {edge};"
    " border-radius:4px; font-size:8.5pt; font-weight:600; padding:0 3px; }}"
    "QPushButton:focus {{ border-color:{accent}; }}"
    "QPushButton:hover {{ background:{hover}; }}"
    "QPushButton:checked {{ background:{on}; color:{ink}; border-color:{on}; }}"
    "QPushButton:disabled {{ color:{dim}; background:{surface}; }}"
)


def _btn_style(on: str) -> str:
    return _BTN.format(on=on, **_C)


_MUTE_STYLE = _btn_style(C["danger"])
_CHIP_STYLE = ("QLabel {{ border-radius:4px; font-size:8.5pt; font-weight:600;"
               " color:{fg}; background:{bg}; border:1px solid {bd}; }}")


class ElideLabel(QLabel):
    """Single-line label that elides to its width; full text goes in the tooltip."""

    def __init__(self, text: str = "", size: float = 9, bold: bool = False):
        super().__init__()
        self._full = ""
        f = QFont(); f.setPointSizeF(size); f.setBold(bold)
        self.setFont(f)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFixedHeight(self.fontMetrics().height() + 2)
        self.setText(text)

    def setText(self, text: str):
        self._full = text
        self._elide()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._elide()

    def _elide(self):
        shown = self.fontMetrics().elidedText(
            self._full, Qt.TextElideMode.ElideRight, max(self.width() - 4, 12))
        QLabel.setText(self, shown)
        self.setToolTip(self._full if shown != self._full else "")


class LevelMeter(QWidget):
    """Two vertical peak bars (fall-off + peak hold) with a dB scale."""

    BAR_W, GAP, SCALE_W = 6, 2, 20

    def __init__(self):
        super().__init__()
        self.setFixedWidth(self.SCALE_W + 2 * self.BAR_W + self.GAP + 2)
        self._db = [METER_FLOOR_DB, METER_FLOOR_DB]
        self._hold = [METER_FLOOR_DB, METER_FLOOR_DB]

    def set_levels(self, l: float, r: float):
        for i, v in enumerate((l, r)):
            db = 20 * math.log10(v) if v > 1e-6 else METER_FLOOR_DB
            self._db[i] = max(db, self._db[i] - 1.5)          # smooth fall
            self._hold[i] = max(db, self._hold[i] - 0.4)
        self.update()

    def reset(self):
        self._db = [METER_FLOOR_DB, METER_FLOOR_DB]
        self._hold = [METER_FLOOR_DB, METER_FLOOR_DB]
        self.update()

    def _y(self, db: float) -> float:
        frac = (min(db, 0.0) - METER_FLOOR_DB) / -METER_FLOOR_DB
        return 4 + (self.height() - 8) * (1 - max(frac, 0.0))

    def paintEvent(self, _):
        p = QPainter(self)
        f = p.font(); f.setPointSizeF(6.5); p.setFont(f)
        p.setPen(QColor(_C["dim"]))
        for db in METER_SCALE:
            y = self._y(db)
            p.drawText(QRectF(0, y - 6, self.SCALE_W - 3, 12),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, str(db))
        x0 = self.SCALE_W
        p.fillRect(QRectF(x0, 4, 2 * self.BAR_W + self.GAP, self.height() - 8), QColor(C["well"]))
        for i in range(2):
            x = x0 + i * (self.BAR_W + self.GAP)
            top = self._y(self._db[i])
            # green → yellow above -12 dB → red above -3 dB
            for lo, hi, col in ((METER_FLOOR_DB, -12, C["m_green"]), (-12, -3, C["m_yellow"]), (-3, 0, C["m_red"])):
                y0, y1 = max(self._y(hi), top), self._y(lo)
                if y1 > y0:
                    p.fillRect(QRectF(x, y0, self.BAR_W, y1 - y0), QColor(col))
            if self._hold[i] > METER_FLOOR_DB:
                p.fillRect(QRectF(x, self._y(self._hold[i]), self.BAR_W, 2),
                           QColor(C["m_red"] if self._hold[i] >= -0.1 else C["m_hold"]))


class MixerStrip(QFrame):
    """One channel strip on a fixed grid:

        title / subtitle · ROWS button rows · meter + fader · value · MUTE
    """
    volume_changed = pyqtSignal(int)
    mute_clicked = pyqtSignal()

    def __init__(self, title: str, subtitle: str, color: str | None = None):
        super().__init__()
        self.setObjectName("strip")
        self.setFixedWidth(STRIP_W)
        self.accent = color or C["handle"]
        self.setStyleSheet(
            f"QFrame#strip {{ background:{C['surface']}; border:none; border-radius:5px; }}")
        self._last_user = 0.0
        self.jacks = (-1, 1)          # patch jacks shown: -1 = in, 1 = out

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(5)

        self.title = ElideLabel(title, 10, bold=True)
        lay.addWidget(self.title)
        self.subtitle = ElideLabel(subtitle, 7.5)
        self.set_subtitle(subtitle)
        lay.addWidget(self.subtitle)

        # fixed button rows (routing / EQ); unused rows stay as blank space
        self.rows: list[QHBoxLayout] = []
        for _ in range(ROWS):
            holder = QWidget()
            holder.setFixedHeight(ROW_H)
            row = QHBoxLayout(holder)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(3)
            lay.addWidget(holder)
            self.rows.append(row)

        mid = QHBoxLayout()
        mid.setSpacing(2)
        self.meter = LevelMeter()
        self.fader = QSlider(Qt.Orientation.Vertical)
        self.fader.setRange(0, 150)
        self.fader.setPageStep(5)
        self.fader.setMinimumHeight(190)
        self.fader.setToolTip("Volume (100% = unity) • double-click: 100%")
        self.fader.setFixedWidth(34)
        self.fader.setStyleSheet(fader_qss(self.accent))
        self.fader.valueChanged.connect(self._on_fader)
        self.fader.mouseDoubleClickEvent = lambda e: self.fader.setValue(100)
        mid.addStretch()
        mid.addWidget(self.meter)
        mid.addSpacing(4)
        mid.addWidget(self.fader)
        mid.addStretch()
        lay.addLayout(mid, 1)

        self.vol_lbl = QLabel("—")
        self.vol_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.vol_lbl.setFixedHeight(18)
        f = QFont(); f.setBold(True)
        self.vol_lbl.setFont(f)
        lay.addWidget(self.vol_lbl)

        self.mute_btn = QPushButton("Mute")
        self.mute_btn.setCheckable(True)
        self.mute_btn.setFixedHeight(ROW_H)
        self.mute_btn.setStyleSheet(_MUTE_STYLE)
        self.mute_btn.clicked.connect(lambda: self.mute_clicked.emit())
        lay.addWidget(self.mute_btn)

        # fader drags are debounced into one pactl call per ~50 ms
        self._send_timer = QTimer(self, singleShot=True, interval=50,
                                  timeout=lambda: self.volume_changed.emit(self.fader.value()))

    def set_path(self, color: str | None):
        """Colour the fader cap after the signal path this strip is on."""
        color = color or C["handle"]
        if color != self.accent:
            self.accent = color
            self.fader.setStyleSheet(fader_qss(color))

    def add_button(self, row: int, text: str, checkable: bool = False,
                   tooltip: str = "", on_color: str | None = None) -> QPushButton:
        b = QPushButton(text)
        b.setCheckable(checkable)
        b.setToolTip(tooltip)
        b.setFixedHeight(ROW_H)
        b.setStyleSheet(_btn_style(on_color or self.accent))
        self.rows[row].addWidget(b)
        return b

    def add_chip(self, row: int, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setFixedHeight(ROW_H)
        self.rows[row].addWidget(lbl)
        set_chip(lbl, False, self.accent)
        return lbl

    def set_subtitle(self, text: str, warn: bool = False):
        self.subtitle.setText(text)
        self.subtitle.setStyleSheet(f"color:{_C['warn'] if warn else _C['dim']};")

    def _on_fader(self, v: int):
        self.vol_lbl.setText(f"{v}%")
        self._last_user = time.monotonic()
        self._send_timer.start()

    def set_state(self, vol: int, muted: bool):
        # don't fight the user (or the debounce) while the fader is moving
        if not self.fader.isSliderDown() and time.monotonic() - self._last_user > 1.0:
            self.fader.blockSignals(True)
            self.fader.setValue(vol)
            self.fader.blockSignals(False)
            self.vol_lbl.setText(f"{vol}%")
        self.mute_btn.setChecked(muted)
        self.mute_btn.setText("Muted" if muted else "Mute")


def set_chip(lbl: QLabel, on: bool, color: str):
    """Non-clickable status chip (e.g. which buses feed an output)."""
    lbl.setStyleSheet(_CHIP_STYLE.format(
        fg=C["ink"] if on else _C["dim"], bg=color if on else "transparent",
        bd=color if on else _C["edge"]))


# fixed nodes the daemon creates (not user-configurable roles)
_MIC_NODES = {"mic_apps": APPS_NODE, "mic_out": MIC_NODE}


class MixerBody(QWidget):
    """Mixer background. Draws a patch cable for every live route in the band
    above the strips: out of the source's right jack, into the target's left."""

    def __init__(self):
        super().__init__()
        self.cables: list[tuple[MixerStrip, MixerStrip, str]] = []
        self.band = True

    def set_cables(self, cables):
        if cables != self.cables:
            self.cables = cables
        self.update()

    def event(self, e):
        if e.type() == QEvent.Type.LayoutRequest:      # strips came, went or moved
            self.update()
        return super().event(e)

    def _jack(self, strip: MixerStrip, slot: int) -> QPointF:
        """slot 1 = out jack; -1, -2… = in jacks, leftwards."""
        top = strip.mapTo(self, QPoint(strip.width() // 2, 0))
        x = 13 if slot > 0 else -13 + (slot + 1) * 16
        return QPointF(top.x() + x, top.y() - 11)

    def _ends(self):
        """[(start, end, source, target, slot, colour)], longest cable first.

        Each colour gets its own jack on the target. The longest takes the
        right-most one, so cables nest instead of covering each other."""
        def dist(c):
            return abs(c[1].x() - c[0].x())
        cables = sorted(((self._jack(a, 1), self._jack(b, -1), a, b, col)
                         for a, b, col in self.cables), key=dist, reverse=True)
        slots: dict[MixerStrip, list[str]] = {}
        out = []
        for p0, _, a, b, col in cables:
            used = slots.setdefault(b, [])
            if col not in used:
                used.append(col)
            slot = -1 - used.index(col)
            out.append((p0, self._jack(b, slot), a, b, slot, col))
        return out

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(C["panel"]))
        if not self.band:
            return
        plugs = {}
        for p0, p1, a, b, slot, col in self._ends():
            color = QColor(col)
            if a.mute_btn.isChecked():                 # nothing is flowing
                color.setAlpha(80)
            plugs[(a, 1)] = plugs[(b, slot)] = color
            dx = p1.x() - p0.x()
            lift = min(BAND_H + 4, 26 + abs(dx) * 0.10)
            path = QPainterPath(p0)
            path.cubicTo(QPointF(p0.x() + dx * 0.12, p0.y() - lift),
                         QPointF(p1.x() - dx * 0.12, p1.y() - lift), p1)
            for pen_col, width in ((QColor(C["panel"]), 6), (color, 3.5)):
                p.setPen(QPen(pen_col, width, cap=Qt.PenCapStyle.RoundCap))
                p.drawPath(path)
        for strip in self.findChildren(MixerStrip):
            if strip.isHidden():
                continue
            slots = set(strip.jacks) | {slot for s, slot in plugs if s is strip}
            for slot in slots:
                p.setPen(QPen(QColor(C["edge_hi"]), 1.5))
                p.setBrush(plugs.get((strip, slot), QColor(C["well"])))
                p.drawEllipse(self._jack(strip, slot), 5.5, 5.5)


class MixerTab(QWidget):
    """Voicemeeter-style panel: apps → buses (with EQ) → hardware outputs.

    Apps are routed to a bus by moving them onto that bus's EQ sink; bus →
    hardware routing stays owned by the daemon (AUX target via state file +
    SIGUSR1), so the daemon and this tab never fight over links.
    """

    def __init__(self, cfg: dict):
        super().__init__()
        self._cfg = cfg
        self._poller: PaPoller | None = None
        self._sink_names: dict[int, str] = {}
        self._app_strips: dict[int, tuple[MixerStrip, MeterSource, QPushButton, QPushButton, QPushButton]] = {}
        self._feeds: dict[str, dict[str, QLabel]] = {}

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        body = self._body = MixerBody()
        self._bands: list[QWidget] = []
        row = QHBoxLayout(body)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(22)
        scroll.setWidget(body)
        outer.addWidget(scroll)

        def section(title: str) -> QHBoxLayout:
            col = QVBoxLayout()
            col.setSpacing(0)
            head = QLabel(title)
            head.setProperty("class", "title")
            col.addWidget(head)
            band = QWidget()                  # MixerBody draws the cables here
            band.setFixedHeight(BAND_H)
            band.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self._bands.append(band)
            col.addWidget(band)
            strips = QHBoxLayout()
            strips.setSpacing(6)
            col.addLayout(strips, 1)
            row.addLayout(col)
            return strips

        self._apps_lay = section("Apps")
        self._no_apps = QLabel("Play something\nand it shows\nup here")
        self._no_apps.setFixedWidth(STRIP_W)
        self._no_apps.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._no_apps.setStyleSheet(
            f"color:{_C['dim']}; border:1px dashed {_C['edge_hi']}; border-radius:5px;")
        self._apps_lay.addWidget(self._no_apps)
        self._apps_lay.addStretch()
        buses_lay = section("Buses")
        outs_lay = section("Outputs")
        ins_lay = section("Microphone")
        row.addStretch()

        # EQ editors live as long as the tab so bypass/edits survive closing
        # the dialog.
        self._eq_editors: dict[str, EqEditor] = {}
        self._eq_dialogs: dict[str, EqDialog] = {}
        self._eq_loaded = False

        self._fixed: dict[str, tuple[MixerStrip, MeterSource | None, str]] = {}
        for role, label in (("main", "MAIN"), ("aux", "AUX")):
            strip = MixerStrip(label, self._node(role), C[role])
            self._add_bus_controls(role, strip)
            buses_lay.addWidget(strip)
            self._fixed[role] = (strip, None, "sink")
        for role, label in (("headphones", "Headphones"), ("speakers", "Speakers")):
            strip = MixerStrip(label, "")
            strip.jacks = (-1,)
            self._feeds[role] = {"main": strip.add_chip(0, "MAIN"),
                                 "aux": strip.add_chip(0, "AUX")}
            outs_lay.addWidget(strip)
            self._fixed[role] = (strip, None, "sink")
        strip = MixerStrip("Mic", "", C["mic"])
        strip.jacks = (1,)
        ins_lay.addWidget(strip)
        self._fixed["mic"] = (strip, None, "source")
        strip = MixerStrip("Apps to mic", "", C["mic"])
        ins_lay.addWidget(strip)
        self._fixed["mic_apps"] = (strip, None, "sink")
        strip = MixerStrip("Virtual mic", "", C["mic"])
        strip.jacks = (-1,)
        self._default_mic_btn = strip.add_button(
            0, "Default mic", checkable=True,
            tooltip="Make this the system's default microphone, so programs set to\n"
                    "'Default' record it. Off = back to your real mic.")
        self._default_mic_btn.clicked.connect(self._set_default_mic)
        ins_lay.addWidget(strip)
        self._fixed["mic_out"] = (strip, None, "source")

        for role, (strip, _, kind) in self._fixed.items():
            strip.volume_changed.connect(lambda v, r=role, k=kind: self._set_volume(k, r, v))
            strip.mute_clicked.connect(lambda r=role, k=kind: self._toggle_mute(k, r))

        self._rebuild_meters()

    # ── setup ─────────────────────────────────────────────────────────────────

    def _node(self, role: str) -> str:
        if role in _MIC_NODES:
            return _MIC_NODES[role]
        return self._cfg.get("nodes", {}).get(role, "")

    def _add_bus_controls(self, role: str, strip: MixerStrip):
        bus = self._node(role)
        # row 0: where the bus goes (same row as the apps' MAIN/AUX picker)
        if role == "aux":
            hp = strip.add_button(0, "HP", checkable=True, tooltip="AUX → Headphones",
                                  on_color=C["aux"])
            spk = strip.add_button(0, "SPK", checkable=True, tooltip="AUX → Speakers",
                                   on_color=C["aux"])
            hp.clicked.connect(lambda: self._set_aux("headphones"))
            spk.clicked.connect(lambda: self._set_aux("speakers"))
            self._aux_btns = (hp, spk)
        else:
            fixed = strip.add_button(0, "HP", tooltip="MAIN always plays to Headphones")
            fixed.setEnabled(False)

        # row 1: EQ editor + bypass
        eq_btn = strip.add_button(1, "EQ", tooltip=f"Edit the EQ on {eq_sink(bus)}")
        byp = strip.add_button(1, "Bypass", checkable=True,
                               tooltip="Bypass this bus's EQ", on_color=_C["warn"])
        if bus in CHAINS:
            editor = EqEditor(bus, C[role])
            self._eq_editors[role] = editor
            editor.bypass.toggled.connect(byp.setChecked)
            byp.toggled.connect(editor.bypass.setChecked)
            eq_btn.clicked.connect(lambda: self._open_eq(role))
        else:
            for b in (eq_btn, byp):
                b.setEnabled(False)
                b.setToolTip(f"No EQ chain defined for '{bus}' in audio_eq.CHAINS")

    def _open_eq(self, role: str):
        self._load_eq()
        if role not in self._eq_dialogs:
            self._eq_dialogs[role] = EqDialog(
                self._eq_editors[role], list(self._eq_editors.values()),
                role.upper(), self)
        dlg = self._eq_dialogs[role]
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _load_eq(self, force: bool = False):
        if self._eq_loaded and not force:
            return
        try:
            dump = pw_dump()
        except Exception:
            return
        for e in self._eq_editors.values():
            e.load(dump)
        self._eq_loaded = all(e.loaded for e in self._eq_editors.values())

    def save_eq(self) -> str | None:
        """Persist the EQ if it was ever loaded/edited this session."""
        if not self._eq_loaded:
            return None
        return save_conf(list(self._eq_editors.values()))

    def _rebuild_meters(self):
        """(Re)create fixed-strip meters from the current node config."""
        for role, (strip, meter, kind) in list(self._fixed.items()):
            if meter:
                meter.stop()
                meter.deleteLater()
            node = self._node(role)
            src = node if kind == "source" else f"{node}.monitor"
            meter = MeterSource(["-d", src], self) if node else None
            if meter:
                meter.levels.connect(strip.meter.set_levels)
                meter.stopped.connect(strip.meter.reset)
            if role in ("main", "aux"):
                strip.set_subtitle(node)
            strip.setToolTip(node)
            self._fixed[role] = (strip, meter, kind)

    def update_cfg(self, cfg: dict):
        self._cfg = cfg
        running = self._poller is not None
        self._rebuild_meters()
        if running:
            self._start_meters()

    # ── lifecycle: everything runs only while the tab is visible ──────────────

    def showEvent(self, e):
        super().showEvent(e)
        self._load_eq()
        if self._poller is None:
            self._poller = PaPoller()
            self._poller.updated.connect(self._on_update)
            self._poller.start()
        self._start_meters()

    def hideEvent(self, e):
        super().hideEvent(e)
        self.stop()

    def _start_meters(self):
        for _, meter, _ in self._fixed.values():
            if meter:
                meter.start()
        for _, meter, *_ in self._app_strips.values():
            meter.start()

    def stop(self):
        if self._poller:
            self._poller.stop()
            self._poller = None
        for _, meter, _ in self._fixed.values():
            if meter:
                meter.stop()
        for _, meter, *_ in self._app_strips.values():
            meter.stop()

    # ── state from PipeWire ───────────────────────────────────────────────────

    def _on_update(self, st: dict):
        if self._poller is None:      # late signal after hide
            return
        sinks = {s["name"]: s for s in st["sinks"]}
        sources = {s["name"]: s for s in st["sources"]}
        self._sink_names = {s["index"]: s["name"] for s in st["sinks"]}

        for role, (strip, _, kind) in self._fixed.items():
            entry = (sources if kind == "source" else sinks).get(self._node(role))
            strip.setEnabled(entry is not None)
            if entry:
                strip.set_state(_vol_pct(entry), entry.get("mute", False))
                if role not in ("main", "aux"):
                    strip.set_subtitle(entry.get("description") or self._node(role))
            elif role not in ("main", "aux"):
                strip.set_subtitle("not connected", warn=True)

        aux = self._aux_target()
        hp, spk = self._aux_btns
        hp.setChecked(aux == "headphones")
        spk.setChecked(aux == "speakers")
        # MAIN always feeds headphones (daemon links it at startup)
        set_chip(self._feeds["headphones"]["main"], True, C["main"])
        set_chip(self._feeds["headphones"]["aux"], aux == "headphones", C["aux"])
        set_chip(self._feeds["speakers"]["main"], False, C["main"])
        set_chip(self._feeds["speakers"]["aux"], aux == "speakers", C["aux"])

        self._default_mic_btn.setChecked(st["default_source"] == MIC_NODE)
        self._mic_apps = load_selection()
        if APPS_NODE in sinks:
            self._fixed["mic_apps"][0].set_subtitle(", ".join(self._mic_apps) or "no apps picked")

        self._update_apps(st["sink_inputs"])
        self._update_cables(aux)

    def _update_cables(self, aux: str):
        fixed = {role: strip for role, (strip, *_) in self._fixed.items()}
        routes = [("main", "headphones", C["main"]), ("aux", aux, C["aux"]),
                  ("mic", "mic_out", C["mic"]), ("mic_apps", "mic_out", C["mic"])]
        cables = [(fixed[a], fixed[b], col) for a, b, col in routes
                  if b in fixed and fixed[a].isEnabled() and fixed[b].isEnabled()]
        for strip, _, b_main, b_aux, b_mic in self._app_strips.values():
            for btn, role in ((b_main, "main"), (b_aux, "aux"), (b_mic, "mic_apps")):
                if btn.isChecked():
                    cables.append((strip, fixed[role], C.get(role, C["mic"])))
        self._body.set_cables(cables)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        # small embedded widget: give the height to the faders instead
        self._body.band = self.height() >= 560
        for band in self._bands:
            band.setFixedHeight(BAND_H if self._body.band else 6)

    def _is_internal(self, props: dict) -> bool:
        name = props.get("node.name", "")
        return (name.endswith("_eq.out") or name.startswith("virt_")
                or props.get("application.name") == METER_CLIENT)

    def _update_apps(self, inputs: list):
        main, aux = self._node("main"), self._node("aux")
        seen = set()
        for si in inputs:
            props = si.get("properties", {})
            if self._is_internal(props):
                continue
            idx = si["index"]
            seen.add(idx)
            if idx not in self._app_strips:
                self._add_app_strip(idx, props)
            strip, _, b_main, b_aux, b_mic = self._app_strips[idx]
            b_mic.setChecked(app_key(props) in self._mic_apps)
            strip.set_state(_vol_pct(si), si.get("mute", False))
            sink = self._sink_names.get(si.get("sink"), "")
            on_main = sink in (main, eq_sink(main))
            on_aux = sink in (aux, eq_sink(aux))
            b_main.setChecked(on_main)
            b_aux.setChecked(on_aux)
            strip.set_path(C["main"] if on_main else C["aux"] if on_aux else None)
            media = props.get("media.name", "")
            if sink in (main, aux):                   # on the raw bus, skipping its EQ
                strip.set_subtitle("Skips EQ, pick bus again", warn=True)
            elif not (on_main or on_aux):
                strip.set_subtitle(f"Plays to {sink}", warn=True)
            else:
                strip.set_subtitle(media)

        for idx in set(self._app_strips) - seen:
            strip, meter, *_ = self._app_strips.pop(idx)
            meter.stop()
            meter.deleteLater()
            strip.deleteLater()
        self._no_apps.setVisible(not self._app_strips)

    def _add_app_strip(self, idx: int, props: dict):
        name = props.get("application.name") or props.get("node.name") or f"#{idx}"
        strip = MixerStrip(name, props.get("media.name", ""))
        strip.jacks = (1,)
        b_main = strip.add_button(0, "MAIN", checkable=True, tooltip="Route to MAIN bus (with EQ)",
                                  on_color=C["main"])
        b_aux = strip.add_button(0, "AUX", checkable=True, tooltip="Route to AUX bus (with EQ)",
                                 on_color=C["aux"])
        b_main.clicked.connect(lambda: self._move_app(idx, "main"))
        b_aux.clicked.connect(lambda: self._move_app(idx, "aux"))
        b_mic = strip.add_button(1, "Send to mic", checkable=True, on_color=C["mic"],
                                 tooltip="Also send this app to the Virtual Mic (you still hear it).\n"
                                         "On a call app, callers would hear themselves.")
        b_mic.clicked.connect(lambda on: self._set_app_mic(app_key(props), on))
        strip.volume_changed.connect(
            lambda v: self._run("pactl", "set-sink-input-volume", str(idx), f"{v}%"))
        strip.mute_clicked.connect(
            lambda: self._run("pactl", "set-sink-input-mute", str(idx), "toggle"))
        meter = MeterSource([f"--monitor-stream={idx}"], self)
        meter.levels.connect(strip.meter.set_levels)
        meter.stopped.connect(strip.meter.reset)
        if self._poller is not None:
            meter.start()
        # before the "No apps" placeholder + trailing stretch
        self._apps_lay.insertWidget(self._apps_lay.count() - 2, strip)
        self._app_strips[idx] = (strip, meter, b_main, b_aux, b_mic)

    # ── actions ───────────────────────────────────────────────────────────────

    @staticmethod
    def _run(*cmd: str):
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _move_app(self, idx: int, role: str):
        bus = self._node(role)
        target = eq_sink(bus) if bus in CHAINS else bus
        # pactl move also stores the choice in WirePlumber's restore-stream,
        # so the app comes back to this bus next time it starts.
        self._run("pactl", "move-sink-input", str(idx), target)

    def _set_app_mic(self, name: str, on: bool):
        # the daemon watches the pick list and does the linking
        set_app_selected(name, on)

    def _set_default_mic(self, on: bool):
        node = MIC_NODE if on else self._node("mic")
        if node:
            self._run("pactl", "set-default-source", node)

    def _set_volume(self, kind: str, role: str, v: int):
        node = self._node(role)
        if node:
            cmd = "set-source-volume" if kind == "source" else "set-sink-volume"
            self._run("pactl", cmd, node, f"{v}%")

    def _toggle_mute(self, kind: str, role: str):
        node = self._node(role)
        if node:
            cmd = "set-source-mute" if kind == "source" else "set-sink-mute"
            self._run("pactl", cmd, node, "toggle")

    def _aux_target(self) -> str:
        sf = Path(self._cfg.get("state_file", "~/.cache/aux-target")).expanduser()
        try:
            return sf.read_text().strip() or "headphones"
        except Exception:
            return "headphones"

    def _set_aux(self, target: str):
        set_aux_target(self._cfg, target)


# ── Tab 5: MIDI Monitor ───────────────────────────────────────────────────────

class MonitorTab(QWidget):
    def __init__(self, cfg: dict):
        super().__init__()
        self._cfg = cfg
        self._worker: MonitorWorker | None = None

        outer = QVBoxLayout(self)

        toolbar = QHBoxLayout()
        self._btn_start = QPushButton("Start monitor")
        self._btn_stop  = QPushButton("Stop monitor")
        self._btn_clear = QPushButton("Clear")
        self._btn_stop.setEnabled(False)
        self._btn_start.clicked.connect(self._start)
        self._btn_stop.clicked.connect(self._stop)
        self._btn_clear.clicked.connect(lambda: self._log.clear())
        toolbar.addWidget(self._btn_start)
        toolbar.addWidget(self._btn_stop)
        toolbar.addStretch()
        toolbar.addWidget(self._btn_clear)
        outer.addLayout(toolbar)

        self._log = QTextEdit()
        self._log.setReadOnly(True)
        self._log.setFont(QFont("monospace", 10))
        self._log.setPlaceholderText(
            "MIDI activity from the device will appear here.\n"
            "Useful for finding note/CC numbers for your keys & knobs."
        )
        outer.addWidget(self._log)

    def _start(self):
        port = self._cfg.get("midi_port", "")
        if not port:
            QMessageBox.warning(self, "Monitor", "No MIDI port configured.")
            return
        if not VENV_PYTHON.exists():
            QMessageBox.critical(self, "Monitor", f"venv not found:\n{VENV_PYTHON}")
            return
        self._worker = MonitorWorker(port)
        self._worker.line_received.connect(self._append)
        self._worker.start()
        self._btn_start.setEnabled(False)
        self._btn_stop.setEnabled(True)
        self._log.append(f"[Monitor] Opened port: {port}")

    def _stop(self):
        if self._worker:
            self._worker.line_received.disconnect(self._append)
            self._worker.stop()         # waits for the thread before we drop it
            self._worker = None
        self._btn_start.setEnabled(True)
        self._btn_stop.setEnabled(False)
        self._log.append("[Monitor] Stopped.")

    def stop(self):
        if self._worker:
            self._stop()

    def _append(self, line: str):
        self._log.append(line)
        self._log.ensureCursorVisible()

    def update_cfg(self, cfg: dict):
        self._cfg = cfg


# ── Main Window ───────────────────────────────────────────────────────────────

def _widget_mode() -> str | None:
    """`--widget[=tab]`: compact single-tab view meant for embedding the panel
    as a desktop widget (e.g. in underlay). Tabs: mixer, controls, audio, monitor."""
    for a in sys.argv[1:]:
        if a == "--widget":
            return "mixer"
        if a.startswith("--widget="):
            return a.split("=", 1)[1] or "mixer"
    return None


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("MIDI Control Panel")
        self.setMinimumSize(580, 560)

        self._cfg = load_config()

        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setSpacing(0)
        root.setContentsMargins(0, 0, 0, 0)

        self._tab_mixer    = MixerTab(self._cfg)
        self._tab_controls = LiveControlTab(self._cfg)
        self._tab_input    = InputTab(self._cfg)
        self._tab_nodes    = AudioNodesTab(self._cfg)
        self._tab_mapping  = MappingTab(self._cfg)
        self._tab_keyboard = KeyboardMappingTab(self._cfg)
        self._tab_settings = SettingsTab(self._cfg)
        self._tab_monitor  = MonitorTab(self._cfg)
        self._tab_audio    = AudioTab(lambda: self._cfg, self._save, self._restore_aux)
        self._tab_setup    = SetupTab(lambda: self._cfg, self._save, self._restore_aux)
        self._tab_setup.open_tab.connect(self._open_tab)
        self._tab_setup.checked.connect(self._on_setup_checked)

        # Sidebar: page list on top, daemon controls at the foot
        side = QWidget()
        side.setFixedWidth(184)
        side_lay = QVBoxLayout(side)
        side_lay.setContentsMargins(12, 16, 12, 14)
        self._nav = QListWidget()
        self._nav.setObjectName("nav")
        self._nav.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        side_lay.addWidget(self._nav, 1)
        self._status = StatusBar()
        self._status.start_clicked.connect(self._start_daemon)
        self._status.stop_clicked.connect(self._stop_daemon)
        self._status.restart_clicked.connect(self._restart_daemon)
        side_lay.addWidget(self._status)
        root.addWidget(side)

        # Page: title + save buttons, then the selected page
        page = QWidget()
        page.setObjectName("page")
        page_lay = QVBoxLayout(page)
        page_lay.setContentsMargins(24, 16, 24, 16)
        page_lay.setSpacing(14)
        head = QWidget()
        head_lay = QHBoxLayout(head)
        head_lay.setContentsMargins(0, 0, 0, 0)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        self._title = QLabel()
        self._title.setProperty("class", "page")
        self._about = QLabel()
        self._about.setProperty("class", "hint")
        self._about.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        titles.addWidget(self._title)
        titles.addWidget(self._about)
        head_lay.addLayout(titles, 1)
        btn_save  = QPushButton("Save")
        btn_apply = QPushButton("Save and restart daemon")
        btn_apply.setProperty("variant", "primary")
        btn_apply.setMinimumWidth(190)      # semibold is wider than the size hint
        btn_save.clicked.connect(self._save)
        btn_apply.clicked.connect(self._save_and_restart)
        head_lay.addWidget(btn_save, 0, Qt.AlignmentFlag.AlignTop)
        head_lay.addWidget(btn_apply, 0, Qt.AlignmentFlag.AlignTop)
        page_lay.addWidget(head)
        self._stack = QStackedWidget()
        page_lay.addWidget(self._stack, 1)
        root.addWidget(page, 1)

        # (page, name, what it's for, max content width); None = gap in the list
        self._pages: dict[QWidget, tuple[QListWidgetItem, QWidget, str, str]] = {}
        for entry in (
            (self._tab_mixer, "Mixer", "Cables show where sound goes. Click MAIN or AUX on an app to move it.", 0),
            (self._tab_controls, "Controls", "Quick mutes and where AUX plays.", 760),
            None,
            (self._tab_audio, "Audio", "Sample rate, buffer and bit depth, and where quality is lost.", 1100),
            (self._tab_nodes, "Audio Nodes", "Which devices are your headphones, speakers and mic.", 860),
            None,
            (self._tab_input, "Input", "Which MIDI port and keyboards the daemon listens to.", 860),
            (self._tab_mapping, "MIDI Mapping", "What each note and knob does.", 860),
            (self._tab_keyboard, "Key Mapping", "What each key does. Use evdev names such as KEY_F21.", 860),
            (self._tab_monitor, "Monitor", "See what your device sends, to find its note and CC numbers.", 1100),
            None,
            (self._tab_settings, "Settings", "Volume response and on-screen messages.", 640),
            (self._tab_setup, "Setup", "Checks what this PC needs and fixes what is missing.", 960),
        ):
            if entry is None:
                gap = QListWidgetItem()
                gap.setFlags(Qt.ItemFlag.NoItemFlags)
                gap.setSizeHint(QSize(0, 14))
                self._nav.addItem(gap)
                continue
            widget, name, about, max_w = entry
            item = QListWidgetItem(name)
            item.setSizeHint(QSize(0, 34))
            self._nav.addItem(item)
            # line content up with the page title
            widget.layout().setContentsMargins(0, 0, 0, 0)
            for box in widget.findChildren(QGroupBox):
                m = box.layout().contentsMargins()
                box.layout().setContentsMargins(0, m.top(), 0, m.bottom())
            if widget is not self._tab_audio:          # sizes its own rows
                for tbl in widget.findChildren(QTableWidget):
                    tbl.verticalHeader().setDefaultSectionSize(36)
            holder = QWidget()
            lay = QHBoxLayout(holder)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.addWidget(widget, 1000)
            if max_w:
                widget.setMaximumWidth(max_w)
                lay.addStretch(1)
            self._stack.addWidget(holder)
            self._pages[widget] = (item, holder, name, about)
        self._nav.currentItemChanged.connect(self._on_nav)
        self._show_page(self._tab_mixer)


        # Poll daemon status every second
        self._poll_timer = QTimer()
        self._poll_timer.timeout.connect(self._poll_status)
        self._poll_timer.start(1000)
        self._poll_status()

        # First-run / new-PC check: prompt if anything required is missing.
        self._setup_prompted = False
        if "--setup" in sys.argv:
            self._show_page(self._tab_setup)
            self._setup_prompted = True
        QTimer.singleShot(300, self._tab_setup.recheck)

        # Widget mode: one tab, no chrome, no size floor, no first-run prompt.
        self._widget = _widget_mode()
        if self._widget:
            tab = {"mixer": self._tab_mixer, "controls": self._tab_controls,
                   "audio": self._tab_audio, "monitor": self._tab_monitor}.get(
                       self._widget, self._tab_mixer)
            self._show_page(tab)
            for w in (side, head, self.statusBar()):
                w.hide()
            page_lay.setContentsMargins(8, 8, 8, 8)
            self.setMinimumSize(0, 0)
            self._setup_prompted = True

        # Keep mapping tab in sync with midi port from input tab
        self._tab_input._midi_combo.currentTextChanged.connect(
            lambda t: self._tab_mapping._cfg.update({"midi_port": t})
        )

    # ── setup / audio integration ─────────────────────────────────────────────

    def _show_page(self, widget: QWidget):
        self._nav.setCurrentItem(self._pages[widget][0])

    def _on_nav(self, item, _previous=None):
        for entry, holder, name, about in self._pages.values():
            if entry is item:
                self._title.setText(name)
                self._about.setText(about)
                self._stack.setCurrentWidget(holder)

    def _on_setup_checked(self, n_fail: int, n_warn: int):
        note = f" ({n_fail} to fix)" if n_fail else f" ({n_warn} tip{'s' * (n_warn != 1)})" if n_warn else ""
        self._pages[self._tab_setup][0].setText("Setup" + note)
        if n_fail and not self._setup_prompted:
            self._setup_prompted = True
            if QMessageBox.question(
                    self, "Setup needed",
                    f"{n_fail} thing(s) MIDI Control needs aren't set up on this PC yet\n"
                    "(packages, virtual sinks, EQ, service…).\n\nOpen the Setup tab now?"
            ) == QMessageBox.StandardButton.Yes:
                self._show_page(self._tab_setup)

    def _open_tab(self, which: str):
        if which == "nodes":
            self._show_page(self._tab_nodes)

    def _restore_aux(self, target: str):
        """After an audio restart the daemon re-links AUX to its startup
        default; put it back where the user had it."""
        if target in ("headphones", "speakers"):
            QTimer.singleShot(1500, lambda: set_aux_target(self._cfg, target))

    # ── config collect ────────────────────────────────────────────────────────

    def _collect(self) -> dict:
        cfg = self._cfg.copy()
        self._tab_input.apply_to(cfg)
        self._tab_nodes.apply_to(cfg)
        self._tab_mapping.apply_to(cfg)
        self._tab_keyboard.apply_to(cfg)
        self._tab_settings.apply_to(cfg)
        return cfg

    def _save(self):
        cfg = self._collect()
        save_config(cfg)
        self._cfg = cfg
        self._tab_controls.update_cfg(cfg)
        self._tab_mixer.update_cfg(cfg)
        self._tab_monitor.update_cfg(cfg)
        eq_err = self._tab_mixer.save_eq()
        if eq_err:
            self.statusBar().showMessage(f"Config saved; EQ {eq_err}", 6000)
        else:
            self.statusBar().showMessage("Config saved.", 3000)

    def _save_and_restart(self):
        self._save()
        self._restart_daemon()

    # ── daemon control ────────────────────────────────────────────────────────

    def _poll_status(self):
        if get_daemon_pid():
            self._status.set_running()
        else:
            self._status.set_stopped()

    def _start_daemon(self):
        # Delegate to systemd — systemctl start on an already-running unit
        # is a no-op, so this can never spawn a second daemon process even
        # if one is already up (started earlier by this panel, by systemd
        # at login, or by another panel window).
        if get_daemon_pid():
            self.statusBar().showMessage("Daemon already running.", 3000)
            return
        if not DAEMON_SCRIPT.exists():
            QMessageBox.critical(self, "Error", f"Daemon not found:\n{DAEMON_SCRIPT}")
            return
        if not VENV_PYTHON.exists():
            QMessageBox.critical(self, "Error", f"Python venv not found:\n{VENV_PYTHON}\nRun:\n  uv venv ~/.venv-midi && uv pip install --python ~/.venv-midi/bin/python mido python-rtmidi")
            return
        self._save()
        ok, err = _systemctl("start")
        if ok:
            self.statusBar().showMessage("Daemon started.", 3000)
        else:
            QMessageBox.critical(self, "Error", f"Failed to start daemon service:\n{err}")

    def _stop_daemon(self):
        ok, err = _systemctl("stop")
        if ok:
            self.statusBar().showMessage("Daemon stopped.", 3000)
        else:
            QMessageBox.critical(self, "Error", f"Failed to stop daemon service:\n{err}")

    def _restart_daemon(self):
        self._save()
        ok, err = _systemctl("restart")
        if ok:
            self.statusBar().showMessage("Daemon restarted.", 3000)
        else:
            QMessageBox.critical(self, "Error", f"Failed to restart daemon service:\n{err}")

    def closeEvent(self, e):
        self._tab_controls.stop()
        self._tab_mixer.stop()
        self._tab_monitor.stop()
        self._tab_audio.stop()
        self._tab_setup.stop()
        self._poll_timer.stop()
        super().closeEvent(e)


# ── entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setApplicationName("MIDI Control")
    apply_theme(app)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())
