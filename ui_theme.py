"""Shared dark theme for MIDI Control Panel + EQ windows.

One palette (C) drives everything: the Qt palette, an app-wide stylesheet
(tabs, inputs, tables, dialogs, popups, tooltips, menus) and the custom-drawn
mixer widgets. apply_theme(app) must run before any window is created.

Widget hints (set with setProperty before the widget is shown):
    QLabel   class="hint"     dim helper text
    QLabel   class="title"    section heading
    QPushButton variant="primary" | "danger" | "success"
"""
from pathlib import Path

from PyQt6.QtGui import QColor, QPalette

C = {
    # surfaces (darkest → lightest)
    "well":    "#0e1013",   # meter / groove background
    "bg":      "#16181c",   # window
    "panel":   "#1b1e23",   # tab pages, mixer body
    "surface": "#23272e",   # group boxes, strips, inputs
    "raised":  "#2c3139",   # buttons
    "hover":   "#353b45",
    "edge":    "#343a43",
    "edge_hi": "#4a525e",
    # text
    "text":    "#e6e6e6",
    "dim":     "#8a929c",
    "faint":   "#5c636d",
    # accents
    "accent":  "#3a7bd5",   # selection, focus, primary
    "app":     "#3a7bd5",
    "bus":     "#d9822b",
    "out":     "#2fa36b",
    "in":      "#9b59b6",
    # states
    "success": "#2fa36b",
    "warn":    "#e0a030",
    "danger":  "#c0392b",
    # tinted button fills for on/off state buttons
    "danger_bg": "#3a1d1d", "danger_fg": "#ffb4ab", "danger_hov": "#4a2222",
    "success_bg": "#173826", "success_fg": "#a6f0c6", "success_hov": "#1d4630",
    "primary_hov": "#4a8be0",
    # slider / fader handle
    "handle":  "#dfe3e8",
    "handle_edge": "#9aa3ad",
    # meters
    "m_green": "#2ecc71",
    "m_yellow": "#f1c40f",
    "m_red":   "#e74c3c",
    "m_hold":  "#dddddd",
}

RADIUS = 5

_ICON_DIR = Path.home() / ".cache/midi-control-theme"

_ICONS = {
    "up":    '<path d="M2 7 L6 3 L10 7" fill="none" stroke="{c}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>',
    "down":  '<path d="M2 4 L6 8 L10 4" fill="none" stroke="{c}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>',
    "check": '<path d="M2.5 6.2 L5 8.6 L9.5 3.4" fill="none" stroke="{c}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>',
    "dot":   '<circle cx="6" cy="6" r="3" fill="{c}"/>',
}


def _icons() -> dict[str, str]:
    """Write the few SVG glyphs QSS needs (arrows, check, radio dot)."""
    _ICON_DIR.mkdir(parents=True, exist_ok=True)
    paths = {}
    for name, body in _ICONS.items():
        for suffix, color in (("", C["text"]), ("_dim", C["faint"]), ("_on", "#ffffff")):
            p = _ICON_DIR / f"{name}{suffix}.svg"
            svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
                   + body.format(c=color) + "</svg>")
            if not p.exists() or p.read_text() != svg:
                p.write_text(svg)
            paths[name + suffix] = p.as_posix()
    return paths


def palette() -> QPalette:
    pal = QPalette()
    R, G = QPalette.ColorRole, QPalette.ColorGroup
    for role, key in (
        (R.Window, "bg"), (R.WindowText, "text"), (R.Base, "surface"),
        (R.AlternateBase, "panel"), (R.Text, "text"), (R.Button, "raised"),
        (R.ButtonText, "text"), (R.BrightText, "#ffffff"), (R.Highlight, "accent"),
        (R.HighlightedText, "#ffffff"), (R.ToolTipBase, "surface"),
        (R.ToolTipText, "text"), (R.PlaceholderText, "faint"), (R.Link, "accent"),
        (R.Light, "edge_hi"), (R.Midlight, "edge"), (R.Mid, "edge"),
        (R.Dark, "well"), (R.Shadow, "#000000"),
    ):
        pal.setColor(role, QColor(C.get(key, key)))
    for role in (R.WindowText, R.Text, R.ButtonText):
        pal.setColor(G.Disabled, role, QColor(C["faint"]))
    pal.setColor(G.Disabled, R.Highlight, QColor(C["edge"]))
    return pal


def stylesheet() -> str:
    i = _icons()
    c = C
    r = RADIUS
    return f"""
* {{ outline: 0; }}
QMainWindow, QDialog, QMessageBox {{ background: {c['bg']}; color: {c['text']}; }}
QWidget {{ color: {c['text']}; selection-background-color: {c['accent']}; selection-color: white; }}
QLabel {{ background: transparent; }}
QLabel[class="hint"] {{ color: {c['dim']}; font-size: 8.5pt; }}
QLabel[class="title"] {{ font-weight: bold; font-size: 10pt; }}
QToolTip {{ background: {c['surface']}; color: {c['text']}; border: 1px solid {c['edge_hi']};
            border-radius: 4px; padding: 4px 6px; }}

/* ── tabs ─────────────────────────────────────────── */
QTabWidget::pane {{ background: {c['panel']}; border: 1px solid {c['edge']};
                    border-radius: {r}px; top: -1px; }}
QTabBar {{ background: transparent; }}
QTabBar::tab {{ background: transparent; color: {c['dim']}; padding: 7px 14px; margin-right: 2px;
                border: 1px solid transparent; border-bottom: 2px solid transparent;
                border-top-left-radius: {r}px; border-top-right-radius: {r}px; }}
QTabBar::tab:hover {{ color: {c['text']}; background: {c['surface']}; }}
QTabBar::tab:selected {{ color: {c['text']}; background: {c['panel']}; border-color: {c['edge']};
                         border-bottom: 2px solid {c['accent']}; font-weight: bold; }}

/* ── group boxes / frames ─────────────────────────── */
QGroupBox {{ background: {c['surface']}; border: 1px solid {c['edge']}; border-radius: {r + 1}px;
             margin-top: 14px; padding: 10px 8px 8px 8px; font-weight: bold; }}
QGroupBox::title {{ subcontrol-origin: margin; subcontrol-position: top left; left: 10px;
                    padding: 0 4px; color: {c['dim']}; }}
QFrame[frameShape="4"], QFrame[frameShape="5"] {{ color: {c['edge']}; background: {c['edge']};
                                                  max-height: 1px; border: none; }}
QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}

/* ── buttons ──────────────────────────────────────── */
QPushButton {{ background: {c['raised']}; color: {c['text']}; border: 1px solid {c['edge']};
               border-radius: {r}px; padding: 5px 12px; min-height: 18px; }}
QPushButton:hover {{ background: {c['hover']}; border-color: {c['edge_hi']}; }}
QPushButton:pressed {{ background: {c['well']}; }}
QPushButton:checked {{ background: {c['accent']}; border-color: {c['accent']}; color: white; }}
QPushButton:disabled {{ background: {c['surface']}; color: {c['faint']}; border-color: {c['edge']}; }}
QPushButton:default, QPushButton[variant="primary"] {{ background: {c['accent']}; border-color: {c['accent']};
                                                      color: white; font-weight: bold; }}
QPushButton:default:hover, QPushButton[variant="primary"]:hover {{ background: {c['primary_hov']}; }}
QPushButton[variant="danger"] {{ background: {c['danger_bg']}; border-color: {c['danger']}; color: {c['danger_fg']}; }}
QPushButton[variant="danger"]:hover {{ background: {c['danger_hov']}; }}
QPushButton[variant="danger"]:checked {{ background: {c['danger']}; color: white; }}
QPushButton[variant="success"] {{ background: {c['success_bg']}; border-color: {c['success']}; color: {c['success_fg']}; }}
QPushButton[variant="success"]:hover {{ background: {c['success_hov']}; }}

/* ── text inputs / spin boxes / combos ────────────── */
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QTextEdit, QPlainTextEdit {{
    background: {c['well']}; color: {c['text']}; border: 1px solid {c['edge']};
    border-radius: {r}px; padding: 4px 6px; }}
QLineEdit:hover, QSpinBox:hover, QDoubleSpinBox:hover, QComboBox:hover {{ border-color: {c['edge_hi']}; }}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus,
QTextEdit:focus, QPlainTextEdit:focus {{ border-color: {c['accent']}; }}
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {{
    color: {c['faint']}; background: {c['surface']}; }}
QSpinBox, QDoubleSpinBox {{ padding-right: 18px; }}
QSpinBox::up-button, QDoubleSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border; width: 16px; background: transparent; border: none; }}
QSpinBox::up-button, QDoubleSpinBox::up-button {{ subcontrol-position: top right; }}
QSpinBox::down-button, QDoubleSpinBox::down-button {{ subcontrol-position: bottom right; }}
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {{ background: {c['hover']}; border-radius: 3px; }}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{ image: url({i['up']}); width: 9px; height: 9px; }}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{ image: url({i['down']}); width: 9px; height: 9px; }}
QSpinBox::up-arrow:disabled, QDoubleSpinBox::up-arrow:disabled {{ image: url({i['up_dim']}); }}
QSpinBox::down-arrow:disabled, QDoubleSpinBox::down-arrow:disabled {{ image: url({i['down_dim']}); }}
QComboBox {{ padding-right: 22px; }}
QComboBox::drop-down {{ subcontrol-origin: padding; subcontrol-position: center right; width: 20px; border: none; }}
QComboBox::down-arrow {{ image: url({i['down']}); width: 10px; height: 10px; }}
QComboBox::down-arrow:disabled {{ image: url({i['down_dim']}); }}
QComboBox QAbstractItemView {{ background: {c['surface']}; color: {c['text']}; border: 1px solid {c['edge_hi']};
                               border-radius: 4px; padding: 3px; selection-background-color: {c['accent']}; }}

/* ── check / radio ────────────────────────────────── */
QCheckBox, QRadioButton {{ spacing: 7px; background: transparent; }}
QCheckBox::indicator, QRadioButton::indicator {{ width: 15px; height: 15px; background: {c['well']};
                                                 border: 1px solid {c['edge_hi']}; }}
QCheckBox::indicator {{ border-radius: 4px; }}
QRadioButton::indicator {{ border-radius: 8px; }}
QCheckBox::indicator:hover, QRadioButton::indicator:hover {{ border-color: {c['accent']}; }}
QCheckBox::indicator:checked {{ background: {c['accent']}; border-color: {c['accent']}; image: url({i['check_on']}); }}
QRadioButton::indicator:checked {{ background: {c['accent']}; border-color: {c['accent']}; image: url({i['dot_on']}); }}
QCheckBox::indicator:disabled, QRadioButton::indicator:disabled {{ background: {c['surface']}; border-color: {c['edge']}; }}

/* ── tables / lists ───────────────────────────────── */
QTableWidget, QTableView, QListWidget, QListView {{ background: {c['well']}; alternate-background-color: {c['panel']};
    border: 1px solid {c['edge']}; border-radius: {r}px; gridline-color: {c['edge']}; }}
QTableWidget::item, QListWidget::item {{ padding: 3px; }}
QTableWidget::item:selected, QListWidget::item:selected {{ background: {c['accent']}; color: white; }}
QListWidget::item:hover {{ background: {c['hover']}; }}
QHeaderView {{ background: transparent; }}
QHeaderView::section {{ background: {c['surface']}; color: {c['dim']}; border: none;
                        border-bottom: 1px solid {c['edge']}; border-right: 1px solid {c['edge']};
                        padding: 5px 6px; font-weight: bold; }}
QTableCornerButton::section {{ background: {c['surface']}; border: none; }}

/* ── scrollbars ───────────────────────────────────── */
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle {{ background: {c['edge_hi']}; border-radius: 3px; min-height: 24px; min-width: 24px; }}
QScrollBar::handle:hover {{ background: {c['dim']}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

/* ── generic sliders (mixer faders override these per strip) ── */
QSlider::groove:vertical {{ background: {c['well']}; width: 6px; border-radius: 3px; }}
QSlider::groove:horizontal {{ background: {c['well']}; height: 6px; border-radius: 3px; }}
QSlider::add-page:vertical, QSlider::sub-page:horizontal {{ background: {c['accent']}; border-radius: 3px; }}
QSlider::handle:vertical {{ background: {c['handle']}; border: 1px solid {c['handle_edge']}; height: 12px;
                            margin: 0 -8px; border-radius: 3px; }}
QSlider::handle:horizontal {{ background: {c['handle']}; border: 1px solid {c['handle_edge']}; width: 12px;
                              margin: -6px 0; border-radius: 3px; }}
QSlider::handle:hover {{ background: white; }}
QSlider::groove:disabled, QSlider::add-page:disabled {{ background: {c['edge']}; }}

/* ── menus / status bar / message boxes ───────────── */
QMenu {{ background: {c['surface']}; border: 1px solid {c['edge_hi']}; border-radius: 4px; padding: 4px; }}
QMenu::item {{ padding: 5px 18px; border-radius: 3px; }}
QMenu::item:selected {{ background: {c['accent']}; color: white; }}
QStatusBar {{ background: {c['bg']}; color: {c['dim']}; border-top: 1px solid {c['edge']}; }}
QStatusBar::item {{ border: none; }}
QMessageBox QLabel {{ color: {c['text']}; }}
QMessageBox QPushButton, QDialogButtonBox QPushButton {{ min-width: 72px; }}
"""


def apply_theme(app) -> None:
    app.setStyle("Fusion")          # predictable base so QSS renders the same everywhere
    app.setPalette(palette())
    app.setStyleSheet(stylesheet())
