#!/usr/bin/env python3
"""Standalone window for the virtual-output EQs (same editor as the
MIDI Control Panel's Mixer tab — see audio_eq.py)."""
import sys

from PyQt6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QTabWidget, QVBoxLayout, QWidget

from audio_eq import CHAINS, EqEditor, pw_dump, save_conf_interactive
from ui_theme import apply_theme


class Main(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Virtual Output EQ")
        self.tabs = QTabWidget()
        self.editors = [EqEditor(bus) for bus in CHAINS]
        for e in self.editors:
            self.tabs.addTab(e, f"{CHAINS[e.bus]}  ({e.bus})")
        reload_btn = QPushButton("Reload from PipeWire")
        reload_btn.clicked.connect(self.reload)
        save = QPushButton("Save (persist)")
        save.setDefault(True)
        save.clicked.connect(lambda: save_conf_interactive(self, self.editors))
        bar = QHBoxLayout()
        bar.addWidget(QLabel("Changes are live. Save keeps them after reboot."), 1)
        bar.addWidget(reload_btn)
        bar.addWidget(save)
        lay = QVBoxLayout(self)
        lay.addWidget(self.tabs)
        lay.addLayout(bar)
        self.reload()

    def reload(self):
        dump = pw_dump()
        for e in self.editors:
            e.load(dump)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setDesktopFileName("virt-eq")
    apply_theme(app)
    w = Main()
    w.resize(900, 560)
    w.show()
    sys.exit(app.exec())
