"""Live EQ editor for the virt_output_eq / virt_aux_output_eq filter-chains
defined in ~/.config/pipewire/pipewire.conf.d/20-virt-eq.conf.

Shared by midi-control-gui.py (Mixer tab) and virt-eq-gui.py (standalone).
Sliders apply instantly via pw-cli (no restart). save_conf() rewrites the conf
so the values survive a reboot / PipeWire restart.
"""
import cmath
import json
import math
import subprocess
from pathlib import Path

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPen
from eq_spectrum import FALL_DB, FLOOR_DB, FREQS, POINTS, Spectrum
from ui_theme import C, fader_qss
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QDoubleSpinBox, QGridLayout, QHBoxLayout, QLabel,
    QMessageBox, QPushButton, QSlider, QVBoxLayout, QWidget,
)

CONF = Path.home() / ".config/pipewire/pipewire.conf.d/20-virt-eq.conf"
RATE = 192000
GAIN_RANGE = 12.0

# Band layout is structural (changing it needs a PipeWire restart), so it is
# fixed here; only Freq/Q/Gain are editable live.
BANDS = [
    ("eq1", "bq_lowshelf",  "Low shelf"),
    ("eq2", "bq_peaking",   "Peak"),
    ("eq3", "bq_peaking",   "Peak"),
    ("eq4", "bq_peaking",   "Peak"),
    ("eq5", "bq_peaking",   "Peak"),
    ("eq6", "bq_highshelf", "High shelf"),
]
DEFAULTS = {
    "pre": (0, 1.0, -3.0),
    "eq1": (105, 0.7, 0.0), "eq2": (250, 1.0, 0.0), "eq3": (1000, 1.0, 0.0),
    "eq4": (3000, 1.0, 0.0), "eq5": (6000, 1.5, 0.0), "eq6": (10000, 0.7, 0.0),
}
# bus null sink -> description of the EQ sink in front of it
CHAINS = {
    "virt_output":     "Virtual Output (EQ)",
    "virt_aux_output": "Virtual Aux Output (EQ)",
}


def eq_sink(bus: str) -> str:
    return f"{bus}_eq"


# ---------------------------------------------------------------- PipeWire --

def pw_dump():
    r = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5)
    return json.loads(r.stdout or "[]")


def find_node(dump, name):
    """Return (id, {"eq1:Gain": val, ...}) for the filter-chain capture node."""
    for o in dump:
        props = o.get("info", {}).get("props", {})
        if o.get("type") == "PipeWire:Interface:Node" and props.get("node.name") == name:
            values = {}
            for p in o["info"].get("params", {}).get("Props", []):
                lst = p.get("params")
                if lst:
                    values.update(dict(zip(lst[::2], lst[1::2])))
            return o["id"], values
    return None, {}


def pw_set(node_id, params):
    flat = " ".join(f'"{k}" {v:.4f}' for k, v in params.items())
    subprocess.run(["pw-cli", "s", str(node_id), "Props", f"{{ params = [ {flat} ] }}"],
                   capture_output=True, timeout=3)


# ---------------------------------------------------------- response curve --

def biquad(kind, f, q, g):
    """RBJ coefficients, matching PipeWire's filter-graph biquad.c."""
    A = 10 ** (g / 40)
    w0 = 2 * math.pi * min(f, RATE / 2 - 1) / RATE
    c, s = math.cos(w0), math.sin(w0)
    if kind == "bq_peaking":
        al = s / (2 * q)
        return (1 + al * A, -2 * c, 1 - al * A), (1 + al / A, -2 * c, 1 - al / A)
    al = s / 2 * math.sqrt(max((A + 1 / A) * (1 / q - 1) + 2, 0))
    sq = 2 * math.sqrt(A) * al
    if kind == "bq_lowshelf":
        return ((A * ((A + 1) - (A - 1) * c + sq), 2 * A * ((A - 1) - (A + 1) * c),
                 A * ((A + 1) - (A - 1) * c - sq)),
                ((A + 1) + (A - 1) * c + sq, -2 * ((A - 1) + (A + 1) * c),
                 (A + 1) + (A - 1) * c - sq))
    return ((A * ((A + 1) + (A - 1) * c + sq), -2 * A * ((A - 1) + (A + 1) * c),
             A * ((A + 1) + (A - 1) * c - sq)),
            ((A + 1) - (A - 1) * c + sq, 2 * ((A - 1) - (A + 1) * c),
             (A + 1) - (A - 1) * c - sq))


def mag_db(coeffs, f):
    (b0, b1, b2), (a0, a1, a2) = coeffs
    z = cmath.exp(-1j * 2 * math.pi * f / RATE)
    h = (b0 + b1 * z + b2 * z * z) / (a0 + a1 * z + a2 * z * z)
    return 20 * math.log10(max(abs(h), 1e-9))


class Curve(QWidget):
    """Response plot with a draggable handle per band.

    Drag a handle: frequency (x) + gain (y). Wheel over a handle: Q.
    Right-click / double-click a handle: that band → 0 dB.
    Right-click empty space: every band → 0 dB (preamp, freqs and Qs kept).

    Behind the curve: the live spectrum of the bus after the EQ (filled) and
    the same audio with the EQ's effect removed (thin line), so the gap between
    them is what the EQ is doing. Its dB scale is separate from the grid and
    slowly follows the pre-EQ loudness, so EQ changes are never scaled away.
    """
    FMIN, FMAX, DB = 20, 20000, 15
    SPEC_SPAN = 60                      # dB from bottom to top edge
    SPEC_TOP_MIN, SPEC_TOP_MAX = -50, 0 # limits for the auto-scaled top edge
    HIT = 11          # px radius for grabbing a handle

    def __init__(self, editor=None):
        super().__init__()
        self.setMinimumHeight(220)
        self.setMouseTracking(True)
        self.editor = editor
        self.color = editor.color if editor else C["accent"]
        self.bands = []   # [(kind, f, q, g)]
        self.points = []  # [(band name, f, q, g)] — handles, shown even when bypassed
        self.pre = 0.0
        self._drag = None
        self._hover = None
        self._cache_key = None
        self._path = QPainterPath()        # EQ response, rebuilt when it changes
        self._resp = [0.0] * POINTS        # EQ response in dB at FREQS
        self._post = [FLOOR_DB] * POINTS
        self._before = [FLOOR_DB] * POINTS
        self._spec_top = -20.0
        self.spectrum = None
        if editor:
            self.spectrum = Spectrum(editor.bus, self)
            self.spectrum.frame.connect(self._on_spectrum)
            QApplication.instance().aboutToQuit.connect(self.spectrum.stop)

    # live spectrum ------------------------------------------------------
    def showEvent(self, e):
        super().showEvent(e)
        if self.spectrum:
            self.spectrum.start()

    def hideEvent(self, e):
        super().hideEvent(e)
        if self.spectrum:
            self.spectrum.stop()
            self._post = [FLOOR_DB] * POINTS
            self._before = [FLOOR_DB] * POINTS

    def _on_spectrum(self, levels):
        self._update_response()
        # no signal: keep "before" on the floor too instead of an inverted curve
        before = [v - g if v > FLOOR_DB else v for v, g in zip(levels, self._resp)]
        post = [max(v, old - FALL_DB) for v, old in zip(levels, self._post)]
        before = [max(v, old - FALL_DB) for v, old in zip(before, self._before)]
        if post != self._post or before != self._before:
            self._post, self._before = post, before
            peak = max(before)
            if peak > FLOOR_DB:
                want = max(self.SPEC_TOP_MIN, min(self.SPEC_TOP_MAX, peak + 14))
                # quick to make room for loud audio, slow to zoom in on quiet
                self._spec_top += max(-0.1, min(0.8, want - self._spec_top))
            self.update()

    def _spec_path(self, levels):
        path = QPainterPath()
        for i, (f, v) in enumerate(zip(FREQS, levels)):
            frac = min((v - self._spec_top) / self.SPEC_SPAN + 1, 1.0)
            pt = QPointF(self.x(f), self.height() * (1 - frac))
            path.moveTo(pt) if i == 0 else path.lineTo(pt)
        return path

    def _paint_spectrum(self, p):
        if max(self._post) <= self._spec_top - self.SPEC_SPAN:
            return
        line = self._spec_path(self._post)
        fill = QPainterPath(line)
        fill.lineTo(QPointF(self.width(), self.height() + 100))
        fill.lineTo(QPointF(0, self.height() + 100))
        fill.closeSubpath()
        col = QColor(C["m_green"])
        col.setAlpha(55)
        p.fillPath(fill, col)
        col.setAlpha(150)
        p.setPen(QPen(col, 1.2))
        p.drawPath(line)
        p.drawText(QPointF(44, 16), "after EQ")
        before = QColor(C["text"])
        before.setAlpha(110)
        p.setPen(QPen(before, 1))
        p.drawPath(self._spec_path(self._before))
        p.drawText(QPointF(56 + p.fontMetrics().horizontalAdvance("after EQ"), 16), "before EQ")

    def _update_response(self):
        """Recompute the EQ response only when a setting or the size changed."""
        key = (self.pre, tuple(self.bands), self.width(), self.height())
        if key == self._cache_key:
            return
        self._cache_key = key
        coeffs = [biquad(k, f, q, g) for k, f, q, g in self.bands]

        def resp(f):
            return self.pre + sum(mag_db(c, f) for c in coeffs)

        self._resp = [resp(f) for f in FREQS]
        self._path = QPainterPath()
        n = max(self.width(), 2)
        for i in range(n):
            db = resp(self.FMIN * (self.FMAX / self.FMIN) ** (i / (n - 1)))
            pt = QPointF(i, self.y(max(-self.DB, min(self.DB, db))))
            self._path.moveTo(pt) if i == 0 else self._path.lineTo(pt)

    def x(self, f):
        return self.width() * math.log10(f / self.FMIN) / math.log10(self.FMAX / self.FMIN)

    def y(self, db):
        return self.height() / 2 - db / self.DB * (self.height() / 2 - 6)

    def f_at(self, x):
        return self.FMIN * (self.FMAX / self.FMIN) ** (max(0, min(x, self.width())) / self.width())

    def db_at(self, y):
        return (self.height() / 2 - y) / (self.height() / 2 - 6) * self.DB

    # interaction --------------------------------------------------------
    def _hit(self, pos):
        best, best_d = None, self.HIT
        for name, f, _, g in self.points:
            d = math.hypot(pos.x() - self.x(f), pos.y() - self.y(g + self.pre))
            if d <= best_d:
                best, best_d = name, d
        return best

    def mousePressEvent(self, e):
        if not self.editor or not self.isEnabled():
            return
        hit = self._hit(e.position())
        if e.button() == Qt.MouseButton.RightButton:
            if hit:
                self.editor.reset_band(hit)
            else:
                self.editor.clear_gains()
        elif e.button() == Qt.MouseButton.LeftButton and hit:
            self._drag = hit
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseDoubleClickEvent(self, e):
        hit = self._hit(e.position())
        if self.editor and hit and e.button() == Qt.MouseButton.LeftButton:
            self.editor.reset_band(hit)

    def mouseMoveEvent(self, e):
        pos = e.position()
        if self._drag:
            # handles are drawn offset by the preamp so they sit on the curve
            g = max(-GAIN_RANGE, min(GAIN_RANGE, self.db_at(pos.y()) - self.pre))
            self.editor.move_band(self._drag, self.f_at(pos.x()), g)
            return
        hover = self._hit(pos)
        if hover != self._hover:
            self._hover = hover
            self.setCursor(Qt.CursorShape.OpenHandCursor if hover else Qt.CursorShape.ArrowCursor)
            self.update()

    def mouseReleaseEvent(self, e):
        if self._drag:
            self._drag = None
            self._hover = self._hit(e.position())
            self.setCursor(Qt.CursorShape.OpenHandCursor if self._hover else Qt.CursorShape.ArrowCursor)
            self.update()

    def wheelEvent(self, e):
        hit = self._drag or self._hit(e.position())
        if self.editor and hit:
            self.editor.scale_q(hit, 1.1 if e.angleDelta().y() > 0 else 1 / 1.1)
            e.accept()
        else:
            e.ignore()

    def leaveEvent(self, _):
        if not self._drag and self._hover:
            self._hover = None
            self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pal = self.palette()
        p.fillRect(self.rect(), QColor(C["well"]))
        grid, label = QPen(QColor(C["panel"]), 1), QPen(QColor(C["dim"]), 1)
        for f in (50, 100, 200, 500, 1000, 2000, 5000, 10000):
            p.setPen(grid)
            p.drawLine(QPointF(self.x(f), 0), QPointF(self.x(f), self.height()))
            p.setPen(label)
            p.drawText(QPointF(self.x(f) + 3, self.height() - 4),
                       f"{f // 1000}k" if f >= 1000 else str(f))
        for db in (-12, -6, 0, 6, 12):
            p.setPen(QPen(QColor(C["faint"] if db == 0 else C["panel"]), 1))
            p.drawLine(QPointF(0, self.y(db)), QPointF(self.width(), self.y(db)))
            p.setPen(pal.text().color() if db == 0 else label)
            p.drawText(QPointF(3, self.y(db) - 3), f"{db:+d}")
        self._paint_spectrum(p)
        self._update_response()
        accent = QColor(self.color)
        p.setPen(QPen(accent, 2.5))
        p.drawPath(self._path)

        # band handles
        active = self._drag or self._hover
        for i, (name, f, q, g) in enumerate(self.points, 1):
            c = QPointF(self.x(f), self.y(g + self.pre))
            r = 9 if name == active else 7
            p.setPen(QPen(pal.text().color() if name == active else accent, 1.5))
            p.setBrush(accent if g != 0 else QColor(C["well"]))
            p.drawEllipse(c, r, r)
            p.setPen(QColor(C["ink"]) if g != 0 else pal.text().color())
            p.drawText(QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r),
                       Qt.AlignmentFlag.AlignCenter, str(i))
        p.setBrush(Qt.BrushStyle.NoBrush)

        # readout for the handle under the mouse / being dragged
        hint = "Drag a point. Scroll on it for Q, right-click to reset it."
        for name, f, q, g in self.points:
            if name == active:
                fs = f"{f / 1000:.2f} kHz" if f >= 1000 else f"{f:.0f} Hz"
                hint = f"{name}:  {fs}   {g:+.1f} dB   Q {q:.2f}"
        p.setPen(pal.text().color())
        p.drawText(QRectF(0, 4, self.width() - 8, 18),
                   Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop, hint)


class ResetSlider(QSlider):
    """QSlider that jumps back to reset_value on double-click."""

    def __init__(self, reset_value: int, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.reset_value = reset_value

    def mouseDoubleClickEvent(self, e):
        self.setValue(self.reset_value)
        e.accept()


# -------------------------------------------------------------- editor ----

class EqEditor(QWidget):
    """Curve + one slider column per band for a single filter-chain node."""

    def __init__(self, bus: str, color: str = C["accent"]):
        super().__init__()
        self.color = color        # the bus's signal colour
        self.bus = bus
        self.node_name = eq_sink(bus)
        self.node_id = None
        self.pending = {}
        self.timer = QTimer(self, singleShot=True, interval=30, timeout=self.flush)

        self.curve = Curve(self)
        self.status = QLabel()
        self.bypass = QCheckBox("Bypass")
        self.bypass.toggled.connect(self.on_bypass)

        grid = QGridLayout()
        self.controls = {}
        cols = [("pre", None, "Preamp")] + BANDS
        for col, (name, kind, title) in enumerate(cols):
            lbl = QLabel(f"<b>{title}</b>", alignment=Qt.AlignmentFlag.AlignCenter)
            val = QLabel("0.0 dB", alignment=Qt.AlignmentFlag.AlignCenter)
            # double-click: bands → 0 dB, preamp → its -3 dB headroom default
            sl = ResetSlider(round(DEFAULTS["pre"][2] * 10) if name == "pre" else 0,
                             Qt.Orientation.Vertical, minimum=int(-GAIN_RANGE * 10),
                             maximum=int(GAIN_RANGE * 10), minimumHeight=180)
            sl.setToolTip("Double-click to reset")
            sl.setMinimumWidth(34)
            sl.setStyleSheet(fader_qss(C["handle"] if name == "pre" else color))
            fr = QDoubleSpinBox(decimals=0, minimum=20, maximum=20000, suffix=" Hz",
                                singleStep=10, keyboardTracking=False)
            q = QDoubleSpinBox(decimals=2, minimum=0.1, maximum=10, singleStep=0.1,
                               prefix="Q ", keyboardTracking=False)
            if name == "pre":
                fr.setEnabled(False); q.setEnabled(False)
                fr.setSpecialValueText("all"); fr.setMinimum(0)
            grid.addWidget(lbl, 0, col)
            grid.addWidget(val, 1, col)
            grid.addWidget(sl, 2, col, Qt.AlignmentFlag.AlignHCenter)
            grid.addWidget(fr, 3, col)
            grid.addWidget(q, 4, col)
            self.controls[name] = (kind, sl, fr, q, val)
            sl.valueChanged.connect(lambda v, n=name: self.changed(n, "Gain", v / 10))
            fr.valueChanged.connect(lambda v, n=name: self.changed(n, "Freq", v))
            q.valueChanged.connect(lambda v, n=name: self.changed(n, "Q", v))

        reset = QPushButton("Flat")
        reset.setAutoDefault(False)
        reset.clicked.connect(self.flat)
        bar = QHBoxLayout()
        bar.addWidget(self.status, 1)
        bar.addWidget(self.bypass)
        bar.addWidget(reset)

        lay = QVBoxLayout(self)
        lay.addWidget(self.curve, 1)
        lay.addLayout(grid)
        lay.addLayout(bar)

    @property
    def loaded(self) -> bool:
        return self.node_id is not None

    # values ------------------------------------------------------------
    def values(self):
        return {n: (fr.value(), q.value(), sl.value() / 10)
                for n, (_, sl, fr, q, _) in self.controls.items()}

    def set_values(self, vals, send=False):
        for n, (f, qv, g) in vals.items():
            _, sl, fr, q, _ = self.controls[n]
            for w in (sl, fr, q):
                w.blockSignals(True)
            sl.setValue(round(g * 10)); fr.setValue(f); q.setValue(qv)
            for w in (sl, fr, q):
                w.blockSignals(False)
            if send:
                self.pending.update({f"{n}:Freq": f, f"{n}:Q": qv, f"{n}:Gain": g})
        self.refresh()
        if send:
            self.timer.start()

    def load(self, dump):
        self.node_id, live = find_node(dump, self.node_name)
        if self.node_id is None:
            self.status.setText(f"{self.node_name} not found — is 20-virt-eq.conf loaded?")
            self.set_values(DEFAULTS)
            self.setEnabled(False)
            return
        self.setEnabled(True)
        vals = {n: tuple(live.get(f"{n}:{k}", d) for k, d in zip(("Freq", "Q", "Gain"), DEFAULTS[n]))
                for n in DEFAULTS}
        # Bypass zeroes gains on the node only; keep the user's slider values.
        if not self.bypass.isChecked():
            self.set_values(vals)
        self.status.setText(f"Live on node {self.node_id} ({self.node_name})")

    # events -------------------------------------------------------------
    def changed(self, band, key, v):
        self.refresh()
        if not self.bypass.isChecked():
            self.pending[f"{band}:{key}"] = v
            self.timer.start()

    def refresh(self):
        vals = self.values()
        for n, (_, sl, _, _, lbl) in self.controls.items():
            lbl.setText(f"{sl.value() / 10:+.1f} dB")
        self.curve.pre = 0.0 if self.bypass.isChecked() else vals["pre"][2]
        self.curve.bands = [] if self.bypass.isChecked() else \
            [(kind, *vals[n]) for n, kind, _ in BANDS]
        self.curve.points = [(n, *vals[n]) for n, _, _ in BANDS]
        self.curve.update()

    # curve handle actions (setting the widgets routes through changed())
    def move_band(self, band, f, g):
        _, sl, fr, _, _ = self.controls[band]
        fr.setValue(round(f))
        sl.setValue(round(g * 10))

    def reset_band(self, band):
        self.controls[band][1].setValue(0)

    def clear_gains(self):
        for n, _, _ in BANDS:
            self.controls[n][1].setValue(0)

    def scale_q(self, band, k):
        q = self.controls[band][3]
        q.setValue(q.value() * k)

    def flush(self):
        if self.node_id is not None and self.pending:
            pw_set(self.node_id, self.pending)
        self.pending = {}

    def on_bypass(self, on):
        vals = self.values()
        self.pending = {f"{n}:Gain": (0.0 if on else vals[n][2]) for n in vals}
        self.timer.start()
        self.refresh()

    def flat(self):
        self.bypass.setChecked(False)
        self.set_values({n: (f, q, 0.0 if n != "pre" else -3.0)
                         for n, (f, q, _) in DEFAULTS.items()}, send=True)


class EqDialog(QDialog):
    """Non-modal window around one EqEditor; Save persists every editor."""

    def __init__(self, editor: EqEditor, all_editors, title: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"EQ — {title}")
        self.resize(900, 620)
        save = QPushButton("Save EQ")
        save.setProperty("variant", "primary")
        save.setDefault(True)
        save.clicked.connect(lambda: save_conf_interactive(self, all_editors))
        bar = QHBoxLayout()
        bar.addWidget(QLabel("Changes are live. Save keeps them after reboot."), 1)
        bar.addWidget(save)
        lay = QVBoxLayout(self)
        lay.addWidget(editor)
        lay.addLayout(bar)


# --------------------------------------------------------------- conf I/O --

def render_conf(chains):
    """chains: [(bus, values)] in file order."""
    head = """\
# Independent EQ in front of each virtual sink (replaces EasyEffects, which can
# only run one global chain and hijacks every stream). Apps play into the *_eq
# sink; its output feeds the untouched null sink, so midi-control-daemon's
# monitor links keep working as before.
#
# Edited live from MIDI Control Panel → Mixer (or virt-eq-gui.py); Save
# rewrites this file.
# Filter types: bq_lowshelf bq_highshelf bq_peaking bq_lowpass bq_highpass bq_notch

context.modules = [
"""
    out = [head]
    for bus, vals in chains:
        desc = CHAINS[bus]
        cap = eq_sink(bus)
        nodes = [("pre", "bq_highshelf")] + [(n, k) for n, k, _ in BANDS]
        node_lines = "\n".join(
            f'                    {{ type = builtin name = {n:<4} label = {k:<12} control = '
            f'{{ "Freq" = {vals[n][0]:g} "Q" = {vals[n][1]:g} "Gain" = {vals[n][2]:g} }} }}'
            for n, k in nodes)
        link_lines = "\n".join(
            f'                    {{ output = "{a}:Out" input = "{b}:In" }}'
            for (a, _), (b, _) in zip(nodes, nodes[1:]))
        out.append(f"""\
    {{   name = libpipewire-module-filter-chain
        args = {{
            node.description = "{desc}"
            media.name       = "{desc}"
            filter.graph = {{
                nodes = [
{node_lines}
                ]
                links = [
{link_lines}
                ]
            }}
            audio.channels = 2
            audio.position = [ FL FR ]
            capture.props = {{
                node.name   = "{cap}"
                media.class = "Audio/Sink"
            }}
            playback.props = {{
                node.name          = "{cap}.out"
                node.passive       = true
                target.object      = "{bus}"
                node.dont-fallback = true
            }}
        }}
    }}
""")
    out.append("]\n")
    return "".join(out)


def save_conf(editors) -> str | None:
    """Write every editor's values to CONF. Returns an error string or None.

    Refuses when an editor never loaded from PipeWire — it would only hold
    DEFAULTS and silently overwrite the saved EQ with a flat one.
    """
    missing = [e.node_name for e in editors if not e.loaded]
    if missing:
        return f"Not saved: {', '.join(missing)} not found in PipeWire."
    try:
        CONF.write_text(render_conf([(e.bus, e.values()) for e in editors]))
    except OSError as e:
        return str(e)
    return None


def save_conf_interactive(parent, editors):
    err = save_conf(editors)
    if err:
        QMessageBox.critical(parent, "Save failed", err)
    else:
        QMessageBox.information(parent, "Saved", f"Written to {CONF}\n(no restart needed)")
