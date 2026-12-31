"""Setup + Audio tabs for MIDI Control Panel.

SetupTab  checklist of everything this app needs on a PC (setup_check.py),
          with per-row Fix buttons and "Fix all".
AudioTab  sample rate / buffer / resampler / per-device bit depth, plus a live
          analysis that turns red wherever the current setup loses quality.
"""
from __future__ import annotations

from typing import Callable

from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QGridLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QMessageBox, QPlainTextEdit, QPushButton,
    QScrollArea, QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

import audio_format as af
import setup_check as sc
from ui_theme import C

SEV_COLOR = {"ok": C["success"], "fail": C["danger"], "loss": C["danger"],
             "warn": C["warn"], "info": C["aux"]}
SEV_FG = {"ok": C["ink"], "fail": "#ffffff", "loss": "#ffffff", "warn": C["ink"], "info": C["ink"]}
SEV_ICON = {"ok": "✓", "fail": "✗", "loss": "✗", "warn": "!", "info": "i"}


class Worker(QThread):
    """Runs fn(log) off the GUI thread; log lines arrive via `line`."""
    line = pyqtSignal(str)
    done = pyqtSignal(object, str)        # result, error ("" if none)

    def __init__(self, fn: Callable, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            self.done.emit(self._fn(self.line.emit), "")
        except Exception as e:               # surfaced in the GUI log
            self.done.emit(None, str(e))


def _chip(sev: str) -> QLabel:
    lbl = QLabel(SEV_ICON[sev])
    lbl.setFixedSize(24, 24)
    lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    lbl.setStyleSheet(f"background:{SEV_COLOR[sev]}; color:{SEV_FG[sev]}; border-radius:12px; font-weight:bold;")
    return lbl


def _hint(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setProperty("class", "hint")
    lbl.setWordWrap(True)
    return lbl


# ── Setup tab ─────────────────────────────────────────────────────────────────

class SetupTab(QWidget):
    """Checklist of system requirements with one-click fixes."""
    open_tab = pyqtSignal(str)            # "nodes"
    checked = pyqtSignal(int, int)        # n_fail, n_warn

    def __init__(self, get_cfg: Callable[[], dict], save_cfg: Callable[[], None],
                 after_audio_restart: Callable[[str], None]):
        super().__init__()
        self._get_cfg = get_cfg
        self._save_cfg = save_cfg
        self._after_restart = after_audio_restart
        self._worker: Worker | None = None
        self._checks: list[sc.Check] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)

        top = QHBoxLayout()
        self._summary = QLabel("Checking this PC…")
        f = QFont(); f.setPointSize(12); f.setBold(True)
        self._summary.setFont(f)
        top.addWidget(self._summary, 1)
        self._btn_recheck = QPushButton("Check again")
        self._btn_fix_all = QPushButton("Fix all")
        self._btn_fix_all.setProperty("variant", "primary")
        self._btn_recheck.clicked.connect(self.recheck)
        self._btn_fix_all.clicked.connect(self._fix_all)
        top.addWidget(self._btn_recheck)
        top.addWidget(self._btn_fix_all)
        outer.addLayout(top)
        outer.addWidget(_hint(
            "Everything MIDI Control needs: packages, the daemon's Python env, PipeWire virtual "
            "sinks + EQ, the background service and launchers. On a new PC, press Fix all — "
            "package installs ask for your password once. Replaced or conflicting files are "
            f"moved to {sc.BACKUP_DIR}, never deleted."))

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self._list = QWidget()
        self._rows = QVBoxLayout(self._list)
        self._rows.setSpacing(6)
        self._rows.setContentsMargins(0, 0, 6, 0)
        self._rows.addStretch()
        scroll.setWidget(self._list)
        outer.addWidget(scroll, 1)

        self._log = QPlainTextEdit()
        self._log.setReadOnly(True)
        self._log.setFixedHeight(130)
        self._log.setPlaceholderText("Fix output appears here.")
        self._log.setFont(QFont("monospace", 9))
        outer.addWidget(self._log)

    # ── checks ────────────────────────────────────────────────────────────────

    def recheck(self):
        if self._worker:
            return
        self._summary.setText("Checking this PC…")
        self._busy(True)
        cfg = self._get_cfg()
        self._run(lambda log: sc.run_checks(cfg), self._show)

    def _show(self, checks, err):
        self._busy(False)
        if err:
            self._append(f"✗ check failed: {err}")
            return
        self._checks = checks
        while self._rows.count() > 1:
            w = self._rows.takeAt(0).widget()
            if w:
                w.deleteLater()
        for c in checks:
            self._rows.insertWidget(self._rows.count() - 1, self._row(c))
        n_fail = sum(c.status == "fail" for c in checks)
        n_warn = sum(c.status == "warn" for c in checks)
        if n_fail:
            text, col = f"{n_fail} item{'s' * (n_fail != 1)} to set up", C["danger_txt"]
        elif n_warn:
            text, col = f"Ready, with {n_warn} suggestion{'s' * (n_warn != 1)}", C["warn"]
        else:
            text, col = "Everything is set up", C["success"]
        self._summary.setText(text)
        self._summary.setStyleSheet(f"color:{col};")
        self._btn_fix_all.setEnabled(any(c.fixable for c in checks))
        self.checked.emit(n_fail, n_warn)

    def _row(self, c: sc.Check) -> QWidget:
        box = QFrame()
        box.setObjectName("checkRow")
        edge = SEV_COLOR[c.status] if c.status != "ok" else C["edge"]
        box.setStyleSheet(f"QFrame#checkRow {{ background:{C['surface']}; border:1px solid {C['edge']};"
                          f" border-left:3px solid {edge}; border-radius:5px; }}")
        lay = QHBoxLayout(box)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(10)
        lay.addWidget(_chip(c.status), 0, Qt.AlignmentFlag.AlignTop)
        text = QVBoxLayout()
        text.setSpacing(2)
        title = QLabel(c.title)
        title.setProperty("class", "title")
        text.addWidget(title)
        if c.detail:
            text.addWidget(_hint(c.detail))
        lay.addLayout(text, 1)
        if c.fixable:
            b = QPushButton(c.fix_label)
            b.setMinimumWidth(110)
            if c.status == "fail":
                b.setProperty("variant", "primary")
            b.clicked.connect(lambda _=False, chk=c: self._fix([chk]))
            lay.addWidget(b, 0, Qt.AlignmentFlag.AlignTop)
        return box

    # ── fixes ─────────────────────────────────────────────────────────────────

    def _fix_all(self):
        todo = [c for c in self._checks if c.fixable]
        if not todo:
            return
        names = "\n".join(f"• {c.title}" for c in todo)
        restart = any(c.restart_audio for c in todo)
        if QMessageBox.question(
                self, "Fix all",
                f"Apply these fixes?\n\n{names}"
                + ("\n\nAudio will cut out for a few seconds while PipeWire restarts." if restart else "")
        ) != QMessageBox.StandardButton.Yes:
            return
        self._fix(todo)

    def _fix(self, checks: list[sc.Check]):
        for c in checks:
            if c.gui_action == "save-config":
                self._save_cfg()
                self._append("wrote config.json")
            elif c.gui_action == "open:nodes":
                self.open_tab.emit("nodes")
        runnable = [c for c in checks if c.fix or c.packages]
        if not runnable:
            self.recheck()
            return
        if len(checks) == 1 and checks[0].restart_audio and QMessageBox.question(
                self, checks[0].fix_label,
                "This restarts PipeWire — audio cuts out for a few seconds. Continue?"
        ) != QMessageBox.StandardButton.Yes:
            return
        cfg = self._get_cfg()
        aux = _read_aux(cfg)
        restart = any(c.restart_audio for c in runnable)
        self._busy(True)
        self._append(f"── fixing {len(runnable)} item(s)")

        def done(ok, err):
            self._busy(False)
            self._save_cfg()              # fixes may fill cfg["audio"]
            self._append("✓ done" if ok and not err else f"✗ finished with errors {err}")
            if restart:
                self._after_restart(aux)
            QTimer.singleShot(2500 if restart else 0, self.recheck)
        self._run(lambda log: sc.run_fixes(runnable, cfg, log), done)

    # ── plumbing ──────────────────────────────────────────────────────────────

    def _run(self, fn, on_done):
        self._worker = Worker(fn, self)
        self._worker.line.connect(self._append)

        def finished(result, err):
            self._worker.wait()
            self._worker = None
            on_done(result, err)
        self._worker.done.connect(finished)
        self._worker.start()

    def _busy(self, busy: bool):
        self._btn_recheck.setEnabled(not busy)
        self._btn_fix_all.setEnabled(not busy)
        self._list.setEnabled(not busy)

    def _append(self, line: str):
        if line:
            self._log.appendPlainText(line)

    def stop(self):
        if self._worker:
            self._worker.wait(10000)


def _read_aux(cfg: dict) -> str:
    from pathlib import Path
    try:
        return Path(cfg.get("state_file", "~/.cache/aux-target")).expanduser().read_text().strip()
    except OSError:
        return ""


# ── Audio tab ─────────────────────────────────────────────────────────────────

QUANTA = [64, 128, 256, 512, 1024, 2048, 4096, 8192]
OUT_ROLES = [("headphones", "Headphones"), ("speakers", "Speakers")]


class AudioTab(QWidget):
    """Sample rate, buffer, resampler and device bit depth + live loss analysis."""

    def __init__(self, get_cfg: Callable[[], dict], save_cfg: Callable[[], None],
                 after_audio_restart: Callable[[str], None]):
        super().__init__()
        self._get_cfg = get_cfg
        self._save_cfg = save_cfg
        self._after_restart = after_audio_restart
        self._devices: dict[str, af.Device] = {}
        self._xruns: dict[str, int] = {}
        self._worker: Worker | None = None
        self._loading = False
        self._loaded: dict | None = None      # values as last loaded/applied

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)

        # ── clock ─────────────────────────────────────────────────────────────
        clock = QGroupBox("Mix bus && clock")
        grid = QGridLayout(clock)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(8)
        self._rate = QComboBox()
        for r in sc.RATE_FAMILY:
            self._rate.addItem(f"{r / 1000:g} kHz", r)
        self._adaptive = QCheckBox("Follow source rate (switch between 44.1 / 48 kHz families)")
        self._quantum = QComboBox()
        self._qmin = QComboBox()
        self._qmax = QComboBox()
        for cb in (self._quantum, self._qmin, self._qmax):
            for q in [32] + QUANTA if cb is self._qmin else QUANTA:
                cb.addItem(str(q), q)
        self._quality = QSpinBox()
        self._quality.setRange(0, 14)
        grid.addWidget(QLabel("Sample rate"), 0, 0)
        grid.addWidget(self._rate, 0, 1)
        grid.addWidget(self._adaptive, 0, 2, 1, 3)
        grid.addWidget(QLabel("Buffer (quantum)"), 1, 0)
        grid.addWidget(self._quantum, 1, 1)
        grid.addWidget(QLabel("min"), 1, 2, Qt.AlignmentFlag.AlignRight)
        grid.addWidget(self._qmin, 1, 3)
        grid.addWidget(QLabel("max"), 1, 4, Qt.AlignmentFlag.AlignRight)
        grid.addWidget(self._qmax, 1, 5)
        grid.addWidget(QLabel("Resample quality"), 2, 0)
        grid.addWidget(self._quality, 2, 1)
        self._quality_lbl = _hint("")
        grid.addWidget(self._quality_lbl, 2, 2, 1, 4)
        self._bus_lbl = QLabel()
        self._bus_lbl.setWordWrap(True)
        grid.addWidget(self._bus_lbl, 3, 0, 1, 6)
        grid.setColumnStretch(6, 1)
        outer.addWidget(clock)

        # ── devices ───────────────────────────────────────────────────────────
        dev_box = QGroupBox("Output devices")
        dev_lay = QVBoxLayout(dev_box)
        self._dev_table = QTableWidget(len(OUT_ROLES), 5)
        self._dev_table.setHorizontalHeaderLabels(["Output", "Supports", "Sample rate", "Bit depth", "Result"])
        self._dev_table.verticalHeader().setVisible(False)
        self._dev_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._dev_table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        hh = self._dev_table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self._dev_table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._dev_rate: dict[str, QComboBox] = {}
        self._dev_fmt: dict[str, QComboBox] = {}
        for row, (role, _) in enumerate(OUT_ROLES):
            self._dev_rate[role] = QComboBox()
            self._dev_fmt[role] = QComboBox()
            self._dev_table.setCellWidget(row, 2, self._dev_rate[role])
            self._dev_table.setCellWidget(row, 3, self._dev_fmt[role])
        dev_lay.addWidget(self._dev_table)
        dev_lay.addWidget(_hint(
            "Bitrate = sample rate × bit depth × 2 channels. “Auto” uses the bus rate when the device "
            "supports it (bit-perfect), otherwise its highest rate, and its deepest bit depth."))
        outer.addWidget(dev_box)

        # ── apply ─────────────────────────────────────────────────────────────
        bar = QHBoxLayout()
        self._pending = QLabel()
        bar.addWidget(self._pending, 1)
        self._btn_revert = QPushButton("Revert")
        self._btn_apply = QPushButton("Apply && restart audio")
        self._btn_apply.setProperty("variant", "primary")
        self._btn_revert.clicked.connect(self.load)
        self._btn_apply.clicked.connect(self._apply)
        bar.addWidget(self._btn_revert)
        bar.addWidget(self._btn_apply)
        outer.addLayout(bar)

        # ── live analysis ─────────────────────────────────────────────────────
        live = QGroupBox("Live signal check")
        live_lay = QVBoxLayout(live)
        self._findings = QTableWidget(0, 3)
        self._findings.setHorizontalHeaderLabels(["", "Where", "What's happening"])
        self._findings.verticalHeader().setVisible(False)
        self._findings.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._findings.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self._findings.setWordWrap(True)
        fh = self._findings.horizontalHeader()
        fh.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        fh.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        fh.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self._findings.setColumnWidth(0, 34)
        live_lay.addWidget(self._findings)
        outer.addWidget(live, 1)

        for w in (self._rate, self._quantum, self._qmin, self._qmax):
            w.currentIndexChanged.connect(self._changed)
        self._adaptive.toggled.connect(self._changed)
        self._quality.valueChanged.connect(self._changed)
        for role, _ in OUT_ROLES:
            self._dev_rate[role].currentIndexChanged.connect(self._changed)
            self._dev_fmt[role].currentIndexChanged.connect(self._changed)

        self._timer = QTimer(self, interval=4000, timeout=self._refresh_live)

    # ── load / edit ───────────────────────────────────────────────────────────

    def load(self):
        cfg = self._get_cfg()
        audio = sc.effective_audio(cfg)
        self._devices = af.probe_devices(cfg)
        self._loading = True
        self._select(self._rate, audio["sample_rate"])
        self._adaptive.setChecked(audio["adaptive_rate"])
        self._select(self._quantum, audio["quantum"])
        self._select(self._qmin, audio["min_quantum"])
        self._select(self._qmax, audio["max_quantum"])
        self._quality.setValue(audio["resample_quality"])
        for row, (role, label) in enumerate(OUT_ROLES):
            d = self._devices.get(role)
            name = QTableWidgetItem(f"{label}\n{d.description if d and d.present else 'not connected'}")
            self._dev_table.setItem(row, 0, name)
            caps = (f"{', '.join(f'{r / 1000:g}' for r in d.rates)} kHz\n"
                    f"{', '.join(f'{af.bits_of(f)}-bit' for f in d.formats)}") if d and d.rates else "—"
            self._dev_table.setItem(row, 1, QTableWidgetItem(caps))
            choice = audio["devices"].get(role, {})
            rc, fc = self._dev_rate[role], self._dev_fmt[role]
            rc.clear(); fc.clear()
            rc.addItem("Auto", "auto")
            fc.addItem("Auto", "auto")
            for r in (d.rates if d else []):
                rc.addItem(f"{r / 1000:g} kHz", r)
            for f in (d.formats if d else []):
                fc.addItem(f"{af.bits_of(f)}-bit ({f})", f)
            self._select(rc, choice.get("rate", "auto"))
            self._select(fc, choice.get("format", "auto"))
            rc.setEnabled(bool(d and d.present))
            fc.setEnabled(bool(d and d.present))
        self._loading = False
        self._fit_dev_table()
        self._loaded = self._values()
        self._changed()

    @staticmethod
    def _select(cb: QComboBox, value):
        i = cb.findData(value)
        cb.setCurrentIndex(i if i >= 0 else 0)

    def _values(self) -> dict:
        return {
            "sample_rate": self._rate.currentData(),
            "adaptive_rate": self._adaptive.isChecked(),
            "quantum": self._quantum.currentData(),
            "min_quantum": self._qmin.currentData(),
            "max_quantum": self._qmax.currentData(),
            "resample_quality": self._quality.value(),
            "devices": {role: {"rate": self._dev_rate[role].currentData() or "auto",
                               "format": self._dev_fmt[role].currentData() or "auto"}
                        for role, _ in OUT_ROLES},
        }

    def _changed(self, *_):
        if self._loading:
            return
        v = self._values()
        rate = v["sample_rate"]
        q = {0: "fastest, audible artefacts", 4: "PipeWire default", 10: "high", 14: "maximum (CPU heavy)"}
        self._quality_lbl.setText(next(t for k, t in sorted(q.items(), reverse=True) if v["resample_quality"] >= k))
        lat = af.latency_ms(v["quantum"], rate)
        bad_q = v["min_quantum"] > v["quantum"] or v["quantum"] > v["max_quantum"]
        self._bus_lbl.setText(
            f"Mix bus: {rate / 1000:g} kHz × 32-bit float × 2 ch = "
            f"<b>{af.bitrate_kbps(rate, 32):,.0f} kbps</b>   •   buffer {v['quantum']} samples = "
            f"<b>{lat:.1f} ms</b> latency"
            + (f"   <span style='color:{C['danger_txt']}'> min ≤ buffer ≤ max is required</span>" if bad_q else ""))
        for row, (role, _) in enumerate(OUT_ROLES):
            d = self._devices.get(role)
            if not d or not d.present:
                self._set_result(row, "—", "")
                continue
            r, f = af.resolve_device(d, v["devices"][role], rate)
            bits = af.bits_of(f)
            problems = []
            if r < rate:
                problems.append(f"downsampled from {rate / 1000:g} kHz")
            if bits < 24:
                problems.append(f"{bits}-bit")
            if d.rates and r not in d.rates:
                problems.append("rate not supported")
            text = f"{r / 1000:g} kHz / {bits}-bit = {af.bitrate_kbps(r, bits):,.0f} kbps"
            self._set_result(row, text + ("\n✗ " + ", ".join(problems) if problems else "\n✓ bit-perfect"),
                             C["danger"] if problems else C["success"])
        dirty = self._dirty()
        self._pending.setText("Not applied yet" if dirty else "")
        self._pending.setStyleSheet(f"color:{C['warn']};")
        self._btn_apply.setEnabled(not bad_q)

    def _fit_dev_table(self):
        """Two-line rows: size every row to its text, then the table to its rows."""
        t = self._dev_table
        t.resizeRowsToContents()
        for row in range(t.rowCount()):
            t.setRowHeight(row, max(t.rowHeight(row), 46))
        t.setFixedHeight(t.horizontalHeader().height() + sum(t.rowHeight(r) for r in range(t.rowCount())) + 4)

    def _dirty(self) -> bool:
        return self._loaded is not None and self._values() != self._loaded

    def _set_result(self, row: int, text: str, color: str):
        item = QTableWidgetItem(text)
        if color:
            item.setForeground(Qt.GlobalColor.white)
            item.setBackground(_qcolor(color, 70))
        self._dev_table.setItem(row, 4, item)
        self._fit_dev_table()

    # ── apply ─────────────────────────────────────────────────────────────────

    def _apply(self):
        if QMessageBox.question(
                self, "Apply audio settings",
                "Write the new PipeWire settings and restart audio?\n"
                "Audio cuts out for a few seconds; routing is restored afterwards."
        ) != QMessageBox.StandardButton.Yes:
            return
        cfg = self._get_cfg()
        cfg["audio"] = self._values()
        self._save_cfg()
        aux = _read_aux(cfg)
        devices = self._devices
        nodes = cfg.get("nodes", {})

        def work(log):
            af.write_audio_config(cfg, devices, log)
            sc.restart_audio_stack(log, [nodes.get("main"), nodes.get("aux")])
        self._btn_apply.setEnabled(False)
        self._pending.setText("Applying…")

        def done(_, err):
            self._worker.wait()
            self._worker = None
            self._after_restart(aux)
            if err:
                QMessageBox.critical(self, "Apply failed", err)
            self._xruns = {}
            QTimer.singleShot(2500, self.load)
        self._worker = Worker(work, self)
        self._worker.done.connect(done)
        self._worker.start()

    # ── live analysis ─────────────────────────────────────────────────────────

    def showEvent(self, e):
        super().showEvent(e)
        if not self._dirty():           # keep unapplied edits across tab switches
            self.load()
        self._refresh_live()
        self._timer.start()

    def hideEvent(self, e):
        super().hideEvent(e)
        self._timer.stop()

    def _refresh_live(self):
        if self._worker:
            return
        cfg = self._get_cfg()
        before = dict(self._xruns)

        def work(log):
            devices = af.probe_devices(cfg)
            now = af.xrun_counts()
            return now, af.analyze(cfg, devices, now, before, self._timer.interval() / 1000 + 2,
                                   _read_aux(cfg))

        def done(result, err):
            self._worker.wait()
            self._worker = None
            if err or not result:
                return
            self._xruns, findings = result
            self._show_findings(findings)
        self._worker = Worker(work, self)
        self._worker.done.connect(done)
        self._worker.start()

    def _show_findings(self, findings: list[af.Finding]):
        t = self._findings
        t.setRowCount(len(findings))
        for row, f in enumerate(findings):
            chip = QTableWidgetItem(SEV_ICON[f.severity])
            chip.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            chip.setForeground(_qcolor(SEV_FG[f.severity], 255))
            chip.setBackground(_qcolor(SEV_COLOR[f.severity], 255))
            t.setItem(row, 0, chip)
            where = QTableWidgetItem(f.where)
            what = QTableWidgetItem(f.message + (f"\n→ {f.hint}" if f.hint else ""))
            if f.severity in ("loss", "warn"):
                for it in (where, what):
                    it.setBackground(_qcolor(SEV_COLOR[f.severity], 45))
            t.setItem(row, 1, where)
            t.setItem(row, 2, what)
        t.resizeRowsToContents()

    def stop(self):
        self._timer.stop()
        if self._worker:
            self._worker.wait(10000)


def _qcolor(hex_color: str, alpha: int):
    from PyQt6.QtGui import QColor
    c = QColor(hex_color)
    c.setAlpha(alpha)
    return c
