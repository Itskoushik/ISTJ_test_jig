"""
graphs_dialog.py — Non-blocking test results graph viewer.

Fixes:
• Bigger dropdown, buttons, legend font
• Per-series normalization: each SI unit plotted as its own series
  so mVrms (451) never dwarfs Vrms (2.0) on the same axis
• Y-axis auto-range with 15% padding so nothing clips
• APX Audio mode uses correct log regex
"""

from PyQt5.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QPushButton,
    QLabel, QComboBox, QScrollArea, QWidget, QSizePolicy, QFrame, QGridLayout
)
from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QFont
import re
import math
import html
import sys
from collections import defaultdict

try:
    import pyqtgraph as pg
    PYQTGRAPH_AVAILABLE = True
except ImportError:
    PYQTGRAPH_AVAILABLE = False

_SERIES_COLORS = [
    (26,  93, 168),
    (211, 47,  47),
    (46, 125,  50),
    (245, 124,   0),
    (123,  31, 162),
    (0,   151, 167),
]

# unit key (lowercase, µ→u) → (SI factor, SI label)
_UNIT_META = {
    "mv":    (1e-3,  "V"),
    "v":     (1,     "V"),
    "kv":    (1e3,   "V"),
    "o":     (1,     "Ω"),
    "ko":    (1e3,   "Ω"),
    "mo":    (1e6,   "Ω"),
    "milliohm": (1e-3, "Ω"),
    "megaohm": (1e6, "Ω"),
    "megavolt": (1e6, "V"),
    "ohm":   (1,     "Ω"),
    "vrms":  (1,     "Vrms"),
    "mvrms": (1e-3,  "Vrms"),
    "uvrms": (1e-6,  "Vrms"),
}

def _unit_key(raw_unit: str) -> str:
    raw = raw_unit.strip()
    # Preserve case-sensitive SI prefixes before normalizing the glyphs.
    if raw == "m\u03a9":
        return "milliohm"
    if raw == "M\u03a9":
        return "megaohm"
    if raw == "MV":
        return "megavolt"
    raw = raw.replace("\u00b5", "u").replace("\u03a9", "o")
    return raw.lower()


class GraphsDialog(QDialog):
    closed = pyqtSignal()

    def __init__(self, parent=None, logs_history=None, inspection_status="Snapshot"):
        super().__init__(parent)
        self._closed_signal_emitted = False
        self.logs_history = logs_history if logs_history is not None else []
        self.setWindowTitle("HAL – Test Results Graph")
        self.setMinimumSize(1060, 700)
        self.setWindowModality(Qt.NonModal)
        self.setStyleSheet("QDialog { background: #f5f7fa; }")
        self.setWindowFlags(
            self.windowFlags()
            | Qt.WindowMaximizeButtonHint
            | Qt.WindowMinimizeButtonHint
            | Qt.WindowStaysOnTopHint
        )
        self._build_ui()
        self._set_inspection_status(inspection_status)
        self._plot_groups = {}
        self._plot_group_order = ()
        self.plot_widget = None
        self._refresh()

        self._timer = QTimer(self)
        self._timer.setInterval(2000)
        self._timer.timeout.connect(self._refresh)
        self._timer.start()

    # ─────────────────────────────────────────────────────────────────────
    # UI
    # ─────────────────────────────────────────────────────────────────────

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(9)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(12)
        title = QLabel("Test Measurement Graph")
        title.setFont(QFont("Arial", 17, QFont.Bold))
        title.setStyleSheet("color: #173b63; background: transparent;")
        title_row.addWidget(title)
        title_row.addStretch(1)

        self.status_label = QLabel("Recorded measurement snapshot")
        self.status_label.setAlignment(Qt.AlignCenter)
        self.status_label.setMinimumHeight(28)
        self.status_label.setContentsMargins(8, 2, 8, 2)
        title_row.addWidget(self.status_label, 0, Qt.AlignVCenter)
        root.addLayout(title_row)

        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setStyleSheet("color:#d8e0e9;")
        root.addWidget(sep)

        if not PYQTGRAPH_AVAILABLE:
            root.addWidget(QLabel(
                "⚠  pyqtgraph is not installed.\n"
                "Run:  pip install pyqtgraph --break-system-packages"
            ))
            self._add_close(root)
            return

        # Controls row
        ctrl = QHBoxLayout()
        ctrl.setSpacing(10)

        show_lbl = QLabel("Show:")
        show_lbl.setFont(QFont("Arial", 11, QFont.Bold))
        show_lbl.setStyleSheet("color:#34465a;")
        ctrl.addWidget(show_lbl)

        self.mode_combo = QComboBox()
        self.mode_combo.setMinimumHeight(38)
        self.mode_combo.setMinimumWidth(330)
        self.mode_combo.setFont(QFont("Arial", 10))
        self.mode_combo.setStyleSheet("""
            QComboBox {
                border: 1px solid #bdc9d6;
                border-radius: 4px;
                padding: 6px 10px;
                background: #ffffff;
                color: #243447;
                font-size: 10pt;
            }
            QComboBox:hover { border-color: #6688aa; }
            QComboBox:focus { border: 1px solid #1a5da8; }
            QComboBox::drop-down { border: none; width: 24px; }
            QComboBox QAbstractItemView {
                font-size: 10pt;
                padding: 4px;
                selection-background-color: #1a5da8;
            }
        """)
        self.mode_combo.addItems([
            "Voltage  (V / mV)",
            "Resistance  (Ω / kΩ / MΩ)",
            "APX Audio  (Vrms / mVrms / µVrms)",
            "All numeric",
        ])
        self.mode_combo.currentIndexChanged.connect(self._refresh)
        ctrl.addWidget(self.mode_combo)
        ctrl.addStretch()

        refresh_btn = QPushButton("⟳  Refresh")
        refresh_btn.setMinimumHeight(38)
        refresh_btn.setMinimumWidth(118)
        refresh_btn.setFont(QFont("Arial", 10, QFont.Bold))
        refresh_btn.setStyleSheet("""
            QPushButton {
                background:#1a5da8; color:white; border:1px solid #174f8e;
                border-radius:4px; padding:6px 14px;
            }
            QPushButton:hover { background:#154a8a; }
            QPushButton:pressed { background:#103b70; }
        """)
        refresh_btn.clicked.connect(self._refresh)
        ctrl.addWidget(refresh_btn)
        root.addLayout(ctrl)

        # Each compatible SI unit gets an independent axis, including All Numeric.
        self.plot_host = QWidget()
        self.plot_layout = QGridLayout(self.plot_host)
        self.plot_layout.setContentsMargins(5, 5, 8, 5)
        self.plot_layout.setSpacing(8)
        self.plot_host.setStyleSheet("background:#f8fafc;")
        plot_scroll = QScrollArea()
        plot_scroll.setWidgetResizable(True)
        plot_scroll.setFrameShape(QFrame.NoFrame)
        plot_scroll.setWidget(self.plot_host)
        plot_scroll.setStyleSheet("QScrollArea{border:1px solid #d5dee8;border-radius:5px;background:#f8fafc;}")
        root.addWidget(plot_scroll, 8)

        # Scrollable legend
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setMinimumHeight(92)
        scroll.setMaximumHeight(175)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setStyleSheet("QScrollArea{border:1px solid #d5dee8;border-radius:5px;background:#ffffff;}")
        leg_w = QWidget()
        leg_w.setStyleSheet("background:#ffffff;")
        leg_lay = QVBoxLayout(leg_w)
        leg_lay.setContentsMargins(12, 8, 12, 8)
        self.legend_label = QLabel("(no data yet)")
        self.legend_label.setFont(QFont("Consolas", 9))
        self.legend_label.setWordWrap(False)
        self.legend_label.setTextFormat(Qt.RichText)
        self.legend_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.legend_label.setStyleSheet("color:#27384a; background:transparent;")
        leg_lay.addWidget(self.legend_label)
        leg_lay.addStretch()
        scroll.setWidget(leg_w)
        root.addWidget(scroll, 1)

        self._add_close(root)

    def _add_close(self, layout):
        btn = QPushButton("✕  Close")
        btn.setMinimumHeight(36)
        btn.setMinimumWidth(112)
        btn.setFont(QFont("Arial", 10, QFont.Bold))
        btn.setStyleSheet("""
            QPushButton {
                background:#edf2f7; color:#26384a; border:1px solid #bdc9d6;
                border-radius:4px; padding:6px 16px;
            }
            QPushButton:hover { background:#e1eaf3; border-color:#8ea5bc; }
            QPushButton:pressed { background:#d3e0ec; }
        """)
        btn.clicked.connect(self.close)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(btn)
        layout.addLayout(row)

    def _set_inspection_status(self, text):
        self.status_label.setText(text)
        if "paused" in text.lower() or "live" in text.lower():
            self.status_label.setStyleSheet(
                "color:#155e45; background:#e7f4ee; border:1px solid #b8ddc9; "
                "border-radius:4px; padding:3px 8px; font:600 9pt Arial;"
            )
        else:
            self.status_label.setStyleSheet(
                "color:#46596d; background:#edf2f7; border:1px solid #d5dee8; "
                "border-radius:4px; padding:3px 8px; font:600 9pt Arial;"
            )

    # ─────────────────────────────────────────────────────────────────────
    # Parsing
    # ─────────────────────────────────────────────────────────────────────

    _NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
    _VOLT_PAT = re.compile(
        r"^(.+?):\s*(" + _NUMBER + r")\s*(mV|V)\b.*?(PASS|FAIL)", re.IGNORECASE)
    _RES_PAT  = re.compile(
        r"^(.+?):\s*(" + _NUMBER + r")\s*(mΩ|kΩ|MΩ|Ω|ohm)(?=\s|$|,|;).*?(PASS|FAIL)", re.IGNORECASE)
    _APX_PAT  = re.compile(
        r"^(.+?):\s*(" + _NUMBER + r")\s*(mVrms|µVrms|uVrms|Vrms)\b.*?(PASS|FAIL)",
        re.IGNORECASE)
    _ALL_PAT  = re.compile(
        r"^(.+?):\s*(" + _NUMBER + r")\s*([A-Za-zΩµk]+).*?(PASS|FAIL)", re.IGNORECASE)

    def _parse_logs(self, mode: int):
        pats = {0: self._VOLT_PAT, 1: self._RES_PAT,
                2: self._APX_PAT,  3: self._ALL_PAT}
        pat = pats.get(mode, self._ALL_PAT)
        results = []
        step = 0
        for entry in self.logs_history:
            if not isinstance(entry, (tuple, list)) or len(entry) < 3:
                continue
            msg = entry[1]
            if not isinstance(msg, str):
                continue
            match = pat.match(msg.strip())
            if not match:
                continue
            label, val_str, unit, pass_fail = (
                match.group(1).strip(), match.group(2),
                match.group(3), match.group(4),
            )
            try:
                raw = float(val_str)
                if not math.isfinite(raw):
                    continue
                unit_key = _unit_key(unit)
                factor, si_unit = _UNIT_META.get(unit_key, (1.0, unit))
                value = raw * factor
                if not math.isfinite(value):
                    continue
                results.append({
                    "step": step, "label": label, "raw": raw,
                    "value": value, "unit": unit, "si_unit": si_unit,
                    "pass": pass_fail.upper() == "PASS",
                })
                step += 1
            except (ValueError, TypeError, OverflowError):
                continue
        return results

    def _refresh(self):
        if not PYQTGRAPH_AVAILABLE:
            return
        import pyqtgraph as pg

        data = self._parse_logs(self.mode_combo.currentIndex())
        if not data:
            if self._plot_group_order:
                self._remove_plot_groups()
            self.legend_label.setText(
                "<span style='color:#607286'>No matching measurements yet. "
                "New readings will appear automatically.</span>"
            )
            return

        # Separate axes ensure incompatible units never share a plotted scale.
        groups = defaultdict(list)
        for point in data:
            groups[point["si_unit"]].append(point)

        group_order = tuple(groups)
        if group_order != self._plot_group_order:
            self._build_plot_groups(group_order, pg)

        legend_lines = []
        for unit, points in groups.items():
            items = self._plot_groups[unit]
            xs = [point["step"] for point in points]
            ys = [point["value"] for point in points]
            items["curve"].setData(xs, ys)

            pass_x, pass_y, fail_x, fail_y = [], [], [], []
            for point in points:
                if point["pass"]:
                    pass_x.append(point["step"])
                    pass_y.append(point["value"])
                else:
                    fail_x.append(point["step"])
                    fail_y.append(point["value"])
            items["pass"].setData(pass_x, pass_y)
            items["fail"].setData(fail_x, fail_y)

            low, high = min(ys), max(ys)
            scale = max(abs(low), abs(high)) or 1.0
            normalized_span = high / scale - low / scale
            pad = max(
                scale * (normalized_span * 0.15 if normalized_span else 0.15),
                math.ulp(scale) * 2,
            )
            plot = items["plot"]
            plot.setYRange(
                max(-sys.float_info.max, low - pad),
                min(sys.float_info.max, high + pad),
                padding=0,
            )
            x_low = min(xs) - 0.4
            x_high = max(xs) + 0.4
            if x_low == x_high:
                x_low, x_high = x_low - 0.5, x_high + 0.5
            plot.setXRange(x_low, x_high, padding=0)

            for point in points:
                marker_color = "#167448" if point["pass"] else "#b4232d"
                marker_text = "✓ PASS" if point["pass"] else "✕ FAIL"
                label = html.escape(point["label"])
                legend_lines.append(
                    f"<span style='color:{marker_color};font-weight:700'>{marker_text}</span>  "
                    f"Step {point['step'] + 1:3d}  {label}  "
                    f"{point['raw']:>10.4f} {html.escape(point['unit'])}"
                )

        self.legend_label.setText(
            "<pre style='font-family:Consolas, Courier New, monospace; "
            "font-size:9pt; white-space:pre; margin:0;'>"
            + "\n".join(legend_lines)
            + "</pre>"
        )

    def _remove_plot_groups(self):
        while self.plot_layout.count():
            item = self.plot_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._plot_groups.clear()
        self._plot_group_order = ()
        self.plot_widget = None

    def _build_plot_groups(self, group_order, pg):
        self._remove_plot_groups()
        for group_index, unit in enumerate(group_order):
            color = _SERIES_COLORS[group_index % len(_SERIES_COLORS)]
            plot = pg.PlotWidget()
            plot.setMinimumHeight(245)
            plot.setBackground("#fbfcfe")
            plot.showGrid(x=True, y=True, alpha=0.28)
            plot.setLabel("left", f"Value ({unit})", color="#26384b", size="10pt")
            plot.setLabel("bottom", "Measurement step", color="#26384b", size="9pt")
            plot.getAxis("left").setStyle(tickFont=QFont("Consolas", 9))
            plot.getAxis("bottom").setStyle(tickFont=QFont("Arial", 9))
            plot.getAxis("left").setWidth(76)
            plot.getAxis("bottom").setHeight(32)
            plot.getPlotItem().layout.setContentsMargins(8, 6, 14, 12)
            self.plot_layout.addWidget(plot, group_index // 2, group_index % 2)

            curve = plot.plot(pen=pg.mkPen(color=color, width=2))
            pass_item = pg.ScatterPlotItem(
                symbol="o", size=10,
                brush=pg.mkBrush(31, 132, 82, 235),
                pen=pg.mkPen("w", width=1),
            )
            fail_item = pg.ScatterPlotItem(
                symbol="x", size=12,
                brush=pg.mkBrush(180, 35, 45, 255),
                pen=pg.mkPen(180, 35, 45, width=2),
            )
            plot.addItem(pass_item)
            plot.addItem(fail_item)
            self._plot_groups[unit] = {
                "plot": plot, "curve": curve, "pass": pass_item, "fail": fail_item,
            }
            if self.plot_widget is None:
                self.plot_widget = plot
        self._plot_group_order = tuple(group_order)

    def closeEvent(self, event):
        self._timer.stop()
        event.accept()
        # Emit while the dialog is still alive. Deferring a bound signal method
        # with QTimer.singleShot can leave a callback targeting the deleted Qt
        # wrapper when callers close and release this dialog immediately.
        if not self._closed_signal_emitted:
            self._closed_signal_emitted = True
            self.closed.emit()
