from PyQt5.QtWidgets import *
from PyQt5.QtCore import pyqtSignal, Qt, QThread
from PyQt5.QtGui import *
from PyQt5.QtCore import QSize , QTimer
from core.screen_utils import sp, responsive_size, responsive_geometry
from screens.lru_selection import Singletestselection
from core.paths import RESOURCES_DIR, PDF_TEST_REPORTS_DIR
from screens.test_reports_screen import EmptyStateDialog
from core.navigation import is_live_widget, navigate_screen
import time
from datetime import datetime


def _disconnect_log(message):
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    print(f"[DISCONNECT] {stamp} {message}")


class DisconnectPopup(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Disconnect")
        self.setFixedSize(responsive_size(0.30, 0.38, min_w=460, min_h=360, max_w=560, max_h=460))
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(sp(30), sp(30), sp(30), sp(50))

        card = QFrame()
        card.setStyleSheet("""
            QFrame {
                background: #ffffff;
                border-radius: 14px;
                border: 1px solid #e5e7eb;
            }
        """)

        shadow = QGraphicsDropShadowEffect(card)
        shadow.setBlurRadius(sp(24))
        shadow.setXOffset(0)
        shadow.setYOffset(sp(6))
        shadow.setColor(QColor(0, 0, 0, 90))
        card.setGraphicsEffect(shadow)

        outer.addWidget(card)

        layout = QVBoxLayout(card)
        layout.setContentsMargins(sp(18), sp(18), sp(18), sp(18))
        layout.setSpacing(sp(12))
        
        # Icon badge (socket.png in a circular red-tinted background)
        icon_wrap = QLabel()
        icon_wrap.setFixedSize(sp(72), sp(72))
        icon_wrap.setAlignment(Qt.AlignCenter)
        icon_wrap.setStyleSheet("""
            QLabel {
                background-color: #fdecea;
                border-radius: %dpx;
            }
        """ % (sp(36)))
        socket_pixmap = QPixmap(str(RESOURCES_DIR / "socket.png"))
        if not socket_pixmap.isNull():
            icon_wrap.setPixmap(socket_pixmap.scaled(sp(34), sp(34), Qt.KeepAspectRatio, Qt.SmoothTransformation))
        layout.addWidget(icon_wrap, 0, Qt.AlignCenter)
        layout.addSpacing(sp(10))

        # Title row
        title = QLabel("Disconnect ISTJ")
        title.setFont(QFont("Arial", sp(15), QFont.Bold))
        title.setAlignment(Qt.AlignCenter)
        title.setStyleSheet("color: #111827; border: none;")
        layout.addWidget(title)

        divider = QFrame()
        divider.setFrameShape(QFrame.HLine)
        divider.setStyleSheet("color: #e5e7eb; background-color: #e5e7eb; max-height: 1px;")
        layout.addWidget(divider)
        layout.addSpacing(sp(6))

        self.sub = QLabel("Do you want to disconnect from ISTJ and return to the connection screen?")
        self.sub.setFont(QFont("Arial", sp(11)))
        self.sub.setWordWrap(True)
        self.sub.setAlignment(Qt.AlignCenter)
        self.sub.setStyleSheet("color: #374151; border: none;")
        layout.addWidget(self.sub)
        layout.addSpacing(sp(10))

        info_box = QFrame()
        info_box.setStyleSheet("""
            QFrame {
                background-color: #eaf2fb;
                border: 1px solid #cfe0f5;
                border-radius: 8px;
            }
        """)
        info_layout = QHBoxLayout(info_box)
        info_layout.setContentsMargins(sp(12), sp(10), sp(12), sp(10))
        info_layout.setSpacing(sp(10))

        info_icon = QLabel("i")
        info_icon.setFixedSize(sp(20), sp(20))
        info_icon.setAlignment(Qt.AlignCenter)
        info_icon.setStyleSheet("""
            background-color: #1a5da8;
            color: white;
            border-radius: %dpx;
            font-weight: bold;
        """ % sp(10))

        info_text = QLabel("Ongoing tests will be stopped and any unsaved data may be lost.")
        info_text.setWordWrap(True)
        info_text.setFont(QFont("Arial", sp(9)))
        info_text.setStyleSheet("color: #1a5da8; border: none;")

        info_layout.addWidget(info_icon, 0, Qt.AlignTop)
        info_layout.addWidget(info_text)
        layout.addWidget(info_box)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setFont(QFont("Arial", sp(10), QFont.Bold))
        self.status.setStyleSheet("color: #1a5da8; border: none;")
        layout.addWidget(self.status)

        layout.addStretch()

        # Buttons row
        btn_row = QHBoxLayout()
        btn_row.setSpacing(sp(12))

        self.no_btn = QPushButton("  Cancel")
        self.no_btn.setFixedSize(sp(180), sp(44))
        self.no_btn.setIcon(QIcon(str(RESOURCES_DIR / "cancel_x.png")))  # or reuse an existing X icon
        self.no_btn.setIconSize(QSize(sp(14), sp(14)))
        self.no_btn.setStyleSheet("""
            QPushButton {
                background: #ffffff;
                border: 1px solid #d1d5db;
                border-radius: 8px;
                font-weight: bold;
                color: #111827;
            }
            QPushButton:hover { background: #f9fafb; }
        """)

        self.yes_btn = QPushButton("  Disconnect")
        self.yes_btn.setFixedSize(sp(180), sp(44))
        socket_btn_icon = QPixmap(str(RESOURCES_DIR / "socket.png"))
        if not socket_btn_icon.isNull():
            self.yes_btn.setIcon(QIcon(socket_btn_icon))
        self.yes_btn.setIconSize(QSize(sp(16), sp(16)))
        self.yes_btn.setStyleSheet("""
            QPushButton {
                background: #d32f2f;
                border: none;
                border-radius: 8px;
                font-weight: bold;
                color: white;
            }
            QPushButton:hover { background: #b71c1c; }
        """)

        btn_row.addStretch()
        btn_row.addWidget(self.no_btn)
        btn_row.addWidget(self.yes_btn)
        btn_row.addStretch()

        layout.addLayout(btn_row)

        self.state = "CONFIRMATION"
        self.no_btn.clicked.connect(self.reject)

    def set_working(self):
        self.state = "DISCONNECTING"
        self.status.setText("Disconnecting... please wait")
        self.yes_btn.setEnabled(False)
        self.no_btn.setEnabled(False)

    def set_success(self):
        self.state = "SUCCESS"
        self.status.setStyleSheet("color: #1b5e20; font-weight: bold;")
        self.status.setText("✓ Disconnected Successfully")
        self.yes_btn.hide()
        self.no_btn.hide()

    def set_already_disconnected(self):
        self.state = "SUCCESS"
        self.status.setStyleSheet("color: #1b5e20; font-weight: bold;")
        self.status.setText("No active PSU session was available to shut down.")
        self.yes_btn.hide()
        self.no_btn.hide()

    def set_failed(self, details=""):
        self.state = "FAILED"
        self.status.setStyleSheet("color: #d32f2f; font-weight: bold;")
        self.status.setText("✗ Disconnect Failed")
        if details:
            self.status.setText(f"Disconnect Failed: {details}")
        self.yes_btn.setEnabled(True)
        self.no_btn.setEnabled(True)
        self.yes_btn.setText("Retry")

    def reject(self):
        if getattr(self, "state", None) == "DISCONNECTING":
            return
        super().reject()

    def closeEvent(self, event):
        if getattr(self, "state", None) == "DISCONNECTING":
            event.ignore()
            return
        super().closeEvent(event)


class DisconnectWorker(QThread):
    completed = pyqtSignal(bool, str)

    def __init__(self, screen):
        super().__init__(screen)
        self.screen = screen

    def run(self):
        try:
            success = self.screen.perform_disconnect_handshake()
            details = getattr(self.screen, "_disconnect_diagnostic", "")
        except Exception as exc:
            success, details = False, f"Unexpected shutdown error: {exc}"
            print(f"[DISCONNECT] Worker exception: {exc}")
        self.completed.emit(bool(success), details)


class TestSelectionScreen(QMainWindow):
    # Pytest sees this imported Qt window in test modules and otherwise tries
    # to collect it as a test class because its name starts with ``Test``.
    __test__ = False

    full_test_requested = pyqtSignal()
    unit_test_requested = pyqtSignal()
    equipment_self_test_requested = pyqtSignal()
    test_reports_requested = pyqtSignal()
    return_to_connection = pyqtSignal()
    


    def __init__(self):
        super().__init__()
        self.connection_worker = None
        self.device_monitor = None
        self._hardware_coordination_locked = False
        self._disconnect_popup = None
        self._disconnect_worker = None
        self._disconnect_navigation_pending = False
        self._disconnect_diagnostic = ""
        self.station_window = None
        self.setUpdatesEnabled(False)   # ✅ Suppress repaints during construction
        self.setWindowTitle("HAL - Test Selection")
        self.setWindowIcon(QIcon(str(RESOURCES_DIR / "istj.png")))
        x, y, w, h = responsive_geometry(0.55, 0.8, min_w=800, min_h=650, max_w=1300, max_h=1000)
        self.setGeometry(x, y, w, h)
        self.setMinimumSize(sp(800), sp(650))
        self.setStyleSheet("background-color: #f5f5f5;")

        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        layout = QVBoxLayout(central_widget)
        layout.setContentsMargins(sp(40), sp(40), sp(40), sp(40))
        layout.setSpacing(sp(18))
        # ==============================
        # TOP HEADER BAR (Logo + Title + Disconnect)
        # ==============================
        top_bar = QFrame()
        top_bar.setStyleSheet("""
            QFrame {
                background-color: #ffffff;
                border-bottom: 1px solid #e0e0e0;
                border-radius: 0px;
            }
        """)
        top_bar.setFixedHeight(sp(80))

        top_layout = QHBoxLayout(top_bar)
        top_layout.setContentsMargins(sp(20), sp(10), sp(20), sp(10))
        top_layout.setSpacing(sp(10))

        # Logo Left
        logo_label = QLabel()
        logo_pixmap = QPixmap(str(RESOURCES_DIR / "hal_logo.png"))
        if not logo_pixmap.isNull():
            logo_pixmap = logo_pixmap.scaledToWidth(sp(140), Qt.SmoothTransformation)
        logo_label.setPixmap(logo_pixmap)
        logo_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        top_layout.addWidget(logo_label)

        top_layout.addStretch()


        # Disconnect Button Right
        disconnect_btn = QPushButton()
        self.disconnect_btn = disconnect_btn
        disconnect_btn.setMinimumHeight(sp(44))
        disconnect_btn.setMinimumWidth(sp(160))
        disconnect_btn.setMaximumWidth(sp(160))
        disconnect_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        disconnect_btn.setFont(QFont("Arial", sp(8), QFont.Bold))
        disconnect_btn.setIconSize(QSize(sp(15), sp(15)))

        disconnect_icon = QPixmap(str(RESOURCES_DIR / "disconnect.png"))
        if not disconnect_icon.isNull():
            disconnect_btn.setIcon(QIcon(disconnect_icon))

        disconnect_btn.setText("DISCONNECT")
        disconnect_btn.setStyleSheet("""
            QPushButton {
                background-color: #d32f2f;
                color: white;
                border: none;
                border-radius: 6px;
                padding: 10px 14px;
                font-weight: bold;
                text-align: center;
            }
            QPushButton:hover {
                background-color: #b71c1c;
            }
            QPushButton:pressed {
                background-color: #a71a1a;
            }
        """)

        disconnect_btn.clicked.connect(self.disconnect_and_return)
        top_layout.addWidget(disconnect_btn, 0, Qt.AlignRight | Qt.AlignVCenter)

        layout.addWidget(top_bar)
        
        # ==============================
        # TITLE BELOW HEADER
        # ==============================
        title_label = QLabel("Select Mode")
        title_label.setFont(QFont("Arial", sp(18), QFont.Bold))
        title_label.setAlignment(Qt.AlignCenter)
        title_label.setStyleSheet("""
            QLabel {
                color: #1a5da8;
                background-color: transparent;
                letter-spacing: 0.6px;
                margin-top: 10px;
                margin-bottom: 10px;
            }
        """)
        layout.addWidget(title_label)




        # Grid Layout Container for 2x2 buttons
        grid_container = QWidget()
        grid_layout = QGridLayout(grid_container)
        grid_layout.setContentsMargins(sp(20), sp(20), sp(20), sp(20))
        grid_layout.setHorizontalSpacing(sp(24))
        grid_layout.setVerticalSpacing(sp(24))

        # =========================
        # ROW 0, COL 0: RUN FULL TEST BUTTON (PRIMARY)
        # =========================
        full_test_btn = QPushButton()
        self.full_test_btn = full_test_btn
        full_test_btn.setMinimumSize(sp(280), sp(200))
        full_test_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        full_test_btn.setStyleSheet("""
            QPushButton {
                background-color: #1a5da8;
                border-radius: 8px;
                padding: 0px;
                margin: 0px;
                border: none;
            }
            QPushButton:hover {
                background-color: #154a8a;
            }
            QPushButton:pressed {
                background-color: #0f3860;
            }
        """)

        full_layout = QVBoxLayout(full_test_btn)
        full_layout.setContentsMargins(0, 0, 0, 0)
        full_layout.setSpacing(sp(16))
        full_layout.setAlignment(Qt.AlignCenter)

        full_icon = QLabel()
        full_icon.setPixmap(QPixmap(str(RESOURCES_DIR / "full_test.png")).scaled(
            64, 64, Qt.KeepAspectRatio, Qt.SmoothTransformation
        ))
        full_icon.setAlignment(Qt.AlignCenter)
        full_icon.setStyleSheet("background-color: transparent; border: none; padding: 0px; margin: 0px;")
        full_icon.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

        full_text = QLabel("RUN FULL TEST")
        full_text.setFont(QFont("Arial", sp(12), QFont.Bold))
        full_text.setStyleSheet("color: white; background-color: transparent; border: none; padding: 0px; margin: 0px; letter-spacing: 0.3px;")
        full_text.setAlignment(Qt.AlignCenter)
        full_text.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        full_layout.addStretch()
        full_layout.addWidget(full_icon, 0, Qt.AlignCenter)
        full_layout.addWidget(full_text, 0, Qt.AlignCenter)
        full_layout.addStretch()

        full_test_btn.clicked.connect(lambda: self.full_test_requested.emit())
        grid_layout.addWidget(full_test_btn, 0, 0)

        # =========================
        # ROW 0, COL 1: RUN SINGLE TEST BUTTON (SECONDARY)
        # =========================
        unit_test_btn = QPushButton()
        self.unit_test_btn = unit_test_btn
        unit_test_btn.setMinimumSize(sp(280), sp(200))
        unit_test_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        unit_test_btn.setStyleSheet("""
            QPushButton {
                background-color: #ffffff;
                border: 2px solid #d5d8dc;
                border-radius: 8px;
                padding: 0px;
                margin: 0px;
            }
            QPushButton:hover {
                background-color: #f8f9fa;
                border: 2px solid #b0b8c1;
            }
            QPushButton:pressed {
                background-color: #f0f2f5;
                border: 2px solid #a0a8b1;
            }
        """)

        unit_layout = QVBoxLayout(unit_test_btn)
        unit_layout.setContentsMargins(0, 0, 0, 0)
        unit_layout.setSpacing(sp(16))
        unit_layout.setAlignment(Qt.AlignCenter)

        unit_icon = QLabel()
        unit_icon.setPixmap(QPixmap(str(RESOURCES_DIR / "unit_test.png")).scaled(
            64, 64, Qt.KeepAspectRatio, Qt.SmoothTransformation
        ))
        unit_icon.setAlignment(Qt.AlignCenter)
        unit_icon.setStyleSheet("background-color: transparent; border: none; padding: 0px; margin: 0px;")
        unit_icon.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

        unit_text = QLabel("RUN SINGLE TEST")
        unit_text.setFont(QFont("Arial", sp(12), QFont.Bold))
        unit_text.setStyleSheet("color: #374151; background-color: transparent; border: none; padding: 0px; margin: 0px; letter-spacing: 0.3px;")
        unit_text.setAlignment(Qt.AlignCenter)
        unit_text.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        unit_layout.addStretch()
        unit_layout.addWidget(unit_icon, 0, Qt.AlignCenter)
        unit_layout.addWidget(unit_text, 0, Qt.AlignCenter)
        unit_layout.addStretch()

        unit_test_btn.clicked.connect(lambda: self.unit_test_requested.emit())
        grid_layout.addWidget(unit_test_btn, 0, 1)

        # =========================
        # ROW 1, COL 0: CALIBRATIONS BUTTON (SECONDARY)
        # =========================
        calibrations_btn = QPushButton()
        self.equipment_self_test_btn = calibrations_btn
        calibrations_btn.setMinimumSize(sp(280), sp(200))
        calibrations_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        calibrations_btn.setStyleSheet("""
            QPushButton {
                background-color: #ffffff;
                border: 2px solid #d5d8dc;
                border-radius: 8px;
                padding: 0px;
                margin: 0px;
            }
            QPushButton:hover {
                background-color: #f8f9fa;
                border: 2px solid #b0b8c1;
            }
            QPushButton:pressed {
                background-color: #f0f2f5;
                border: 2px solid #a0a8b1;
            }
        """)

        calib_layout = QVBoxLayout(calibrations_btn)
        calib_layout.setContentsMargins(0, 0, 0, 0)
        calib_layout.setSpacing(sp(16))
        calib_layout.setAlignment(Qt.AlignCenter)

        calib_icon = QLabel()
        calib_icon.setPixmap(QPixmap(str(RESOURCES_DIR / "calibrations.png")).scaled(
            sp(64), sp(64), Qt.KeepAspectRatio, Qt.SmoothTransformation
        ) if QPixmap(str(RESOURCES_DIR / "calibrations.png")).isNull() == False else QPixmap(sp(64), sp(64)))
        calib_icon.setAlignment(Qt.AlignCenter)
        calib_icon.setStyleSheet("background-color: transparent; border: none; padding: 0px; margin: 0px;")
        calib_icon.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

        calib_text = QLabel("EQUIPMENT SELF TEST")
        calib_text.setFont(QFont("Arial", sp(12), QFont.Bold))
        calib_text.setStyleSheet("color: #374151; background-color: transparent; border: none; padding: 0px; margin: 0px; letter-spacing: 0.3px;")
        calib_text.setAlignment(Qt.AlignCenter)
        calib_text.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        calib_layout.addStretch()
        calib_layout.addWidget(calib_icon, 0, Qt.AlignCenter)
        calib_layout.addWidget(calib_text, 0, Qt.AlignCenter)
        calib_layout.addStretch()

        # Placeholder functionality for calibrations
        calibrations_btn.clicked.connect(self.on_calibrations_clicked)
        grid_layout.addWidget(calibrations_btn, 1, 0)

        # =========================
        # ROW 1, COL 1: TEST REPORTS BUTTON (SECONDARY)
        # =========================
        reports_btn = QPushButton()
        self.reports_btn = reports_btn
        reports_btn.setMinimumSize(sp(280), sp(200))
        reports_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        reports_btn.setStyleSheet("""
            QPushButton {
                background-color: #ffffff;
                border: 2px solid #d5d8dc;
                border-radius: 8px;
                padding: 0px;
                margin: 0px;
            }
            QPushButton:hover {
                background-color: #f8f9fa;
                border: 2px solid #b0b8c1;
            }
            QPushButton:pressed {
                background-color: #f0f2f5;
                border: 2px solid #a0a8b1;
            }
        """)

        reports_layout = QVBoxLayout(reports_btn)
        reports_layout.setContentsMargins(0, 0, 0, 0)
        reports_layout.setSpacing(sp(16))
        reports_layout.setAlignment(Qt.AlignCenter)

        reports_icon = QLabel()
        reports_icon.setPixmap(QPixmap(str(RESOURCES_DIR / "test_reports.png")).scaled(
            sp(64), sp(64), Qt.KeepAspectRatio, Qt.SmoothTransformation
        ) if QPixmap(str(RESOURCES_DIR / "test_reports.png")).isNull() == False else QPixmap(sp(64), sp(64)))
        reports_icon.setAlignment(Qt.AlignCenter)
        reports_icon.setStyleSheet("background-color: transparent; border: none; padding: 0px; margin: 0px;")
        reports_icon.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

        reports_text = QLabel("PRINT REPORT")
        reports_text.setFont(QFont("Arial", sp(12), QFont.Bold))
        reports_text.setStyleSheet("color: #374151; background-color: transparent; border: none; padding: 0px; margin: 0px; letter-spacing: 0.3px;")
        reports_text.setAlignment(Qt.AlignCenter)
        reports_text.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        reports_layout.addStretch()
        reports_layout.addWidget(reports_icon, 0, Qt.AlignCenter)
        reports_layout.addWidget(reports_text, 0, Qt.AlignCenter)
        reports_layout.addStretch()

        # Placeholder functionality for reports
        reports_btn.clicked.connect(self.on_reports_clicked)
        grid_layout.addWidget(reports_btn, 1, 1)

        # Set equal column and row stretches
        grid_layout.setColumnStretch(0, 1)
        grid_layout.setColumnStretch(1, 1)
        grid_layout.setRowStretch(0, 1)
        grid_layout.setRowStretch(1, 1)

        layout.addWidget(grid_container, 1)
        layout.addStretch()
        self.setUpdatesEnabled(True)

    def on_calibrations_clicked(self):
        if self._hardware_coordination_locked:
            return
        self.equipment_self_test_requested.emit()

    def set_hardware_coordination_locked(self, locked: bool):
        """Keep hardware entry points disabled until equipment leave cleanup finishes."""
        self._hardware_coordination_locked = bool(locked)
        enabled = not self._hardware_coordination_locked
        for name in (
            "disconnect_btn", "full_test_btn", "unit_test_btn",
            "equipment_self_test_btn",
        ):
            button = getattr(self, name, None)
            if button is not None:
                button.setEnabled(enabled)
    def open_station_selection(self):
        if self._hardware_coordination_locked:
            return False
        if not is_live_widget(self.station_window):
            self.station_window = Singletestselection(
                self, psu_owner=self.connection_worker,
                instrument_registry=getattr(self, "instrument_registry", None),
            )
        else:
            self.station_window.psu_owner = self.connection_worker
            self.station_window.instrument_registry = getattr(self, "instrument_registry", None)
        # self.station_window.return_to_connection.connect(self.return_to_connection.emit)
        return navigate_screen(self, self.station_window)
    def on_reports_clicked(self):
        pdf_files = list(PDF_TEST_REPORTS_DIR.glob("*.pdf"))

        if not pdf_files:
            EmptyStateDialog(
                self,
                title="No Test Reports",
                icon_path=RESOURCES_DIR / "pdf.png",
                heading="No test reports found",
                description_lines=[
                    "There are currently no PDF reports available.",
                    "Run tests and generate reports to see them here.",
                ],
                tip_icon_path=RESOURCES_DIR / "lab.png",
                tip_title="Generate reports",
                tip_desc="Run your tests to generate PDF reports that will appear here.",
            ).exec_()
            return

        # PDFs exist → ask application to open Test Reports
        self.test_reports_requested.emit()



    def disconnect_and_return(self):
        if self._hardware_coordination_locked:
            return
        if self._disconnect_worker is not None or self._disconnect_popup is not None:
            return
        popup = DisconnectPopup(self)
        self._disconnect_popup = popup
        popup.yes_btn.clicked.connect(lambda: self._start_disconnect(popup))
        popup.finished.connect(lambda _result: self._clear_disconnect_popup(popup))
        popup.exec_()

    def _clear_disconnect_popup(self, popup):
        if self._disconnect_popup is popup:
            self._disconnect_popup = None

    def _start_disconnect(self, popup):
        if popup is not self._disconnect_popup or self._disconnect_worker is not None:
            return
        if popup.state not in ("CONFIRMATION", "FAILED"):
            return
        self._disconnect_navigation_pending = False
        self._disconnect_diagnostic = ""
        popup.set_working()
        app = QApplication.instance()
        request_shutdown = getattr(app, "_request_psu_disconnect", None)
        if callable(request_shutdown):
            if not request_shutdown(
                    self,
                    lambda success, diagnostic, already_disconnected:
                        self._on_disconnect_complete(success, diagnostic, already_disconnected)):
                popup.set_failed("A PSU shutdown is already in progress.")
                return
            self._disconnect_worker = getattr(app, "_shutdown_thread", None)
            if self._disconnect_worker is not None:
                worker = self._disconnect_worker
                worker.finished.connect(lambda w=worker: self._on_disconnect_worker_finished(w))
            return
        # Do not fall back to a screen-owned PSU transaction. The application
        # coordinator is the only component allowed to quiesce consumers,
        # resolve the authoritative handle/lock, and close the session.
        popup.set_failed(
            "The application PSU shutdown coordinator is unavailable. "
            "No PSU shutdown was attempted."
        )
        print("[DISCONNECT] Application PSU shutdown coordinator unavailable")

    def _on_disconnect_worker_finished(self, worker):
        if self._disconnect_worker is worker:
            self._disconnect_worker = None
        print("[DISCONNECT] Shutdown worker finished and cleaned up")

    def _on_disconnect_complete(self, success, diagnostic, already_disconnected=False):
        popup = self._disconnect_popup
        if popup is None:
            return
        if not success:
            popup.set_failed(diagnostic)
            print(f"[DISCONNECT] Shutdown failed: {diagnostic}")
            return
        if already_disconnected:
            popup.set_already_disconnected()
        else:
            popup.set_success()
        self._disconnect_navigation_pending = True
        print("[DISCONNECT] CH3 OFF verified; CH1 and CH2 output states were preserved")
        QTimer.singleShot(700, self._finish_disconnect_navigation)

    def _finish_disconnect_navigation(self):
        if not self._disconnect_navigation_pending:
            return
        worker = self._disconnect_worker
        if worker is not None and worker.isRunning():
            QTimer.singleShot(100, self._finish_disconnect_navigation)
            return
        if worker is not None:
            self._disconnect_worker = None
        self._disconnect_navigation_pending = False
        popup = self._disconnect_popup
        if popup is not None:
            popup.accept()
        print("[NAV] Returning to Connection Screen after verified disconnect")
        self.return_to_connection.emit()
        self.close()

    def perform_disconnect_handshake(self) -> bool:
        """Verify only CH3 OFF on the authoritative ConnectionWorker session."""
        from psu.psu_transactions import run_psu_transaction

        monitor = self.device_monitor
        worker = self.connection_worker
        if worker is None:
            self._disconnect_diagnostic = "Authoritative ConnectionWorker PSU owner is unavailable."
            return False

        paused = False
        keep_monitor_paused = False
        try:
            if monitor is not None:
                if not monitor.pause_for_self_test():
                    raise RuntimeError("Device Monitor could not quiesce PSU consumers")
                paused = True
            lock = getattr(worker, "psu_lock", None)
            if lock is None:
                raise RuntimeError("Shared ConnectionWorker PSU lock is unavailable")
            if monitor is not None:
                monitor_lock = getattr(monitor, "_psu_lock", None)
                if monitor_lock is not None and monitor_lock is not lock:
                    raise RuntimeError("Device Monitor does not share the ConnectionWorker PSU lock")

            results = {}
            def shutdown(inst):
                inst.write("OUTP CH3,OFF")
                raw = inst.query("OUTP? CH3")
                state = str(raw).strip().upper()
                results[3] = state
                return state in ("OFF", "0")

            verified = run_psu_transaction(worker, lock, None, shutdown)
            if not verified:
                raise RuntimeError(f"CH3 OFF was not verified (OUTP? CH3={results.get(3)!r})")
            self._disconnect_diagnostic = ""
            _disconnect_log("CH3 OFF verified; CH1 and CH2 output states were preserved")
            self._set_disconnect_state_disconnected()
            keep_monitor_paused = True
            return True
        except Exception as exc:
            self._disconnect_diagnostic = str(exc)
            _disconnect_log(f"CH3-only Disconnect failed: {self._disconnect_diagnostic}")
            return False
        finally:
            if paused and not keep_monitor_paused and self.device_monitor is not None:
                try:
                    self.device_monitor.resume_after_self_test()
                except Exception as exc:
                    _disconnect_log(f"Device Monitor resume after failed Disconnect failed: {exc}")

    def _set_disconnect_state_disconnected(self):
        print("[DISCONNECT] ISTJ state marked disconnected for fresh connection-screen discovery")
        worker = self.connection_worker
        monitor = self.device_monitor
        # DisconnectWorker has already paused Device Monitor (when present)
        # and verified all outputs OFF. Close the owner handle only now, while
        # holding the same I/O lock used by every PSU consumer.
        owner_handle = getattr(worker, "psu_inst", None) if worker is not None else None
        owner_lock = getattr(worker, "psu_lock", None) if worker is not None else None
        if owner_handle is not None and owner_lock is not None:
            try:
                with owner_lock:
                    # Close exactly the published ConnectionWorker handle that
                    # completed the CH3 OFF transaction. The monitor registry
                    # is a consumer cache and must not replace the owner handle.
                    owner_handle.close()
                    publish = getattr(worker, "publish_psu_session", None)
                    if callable(publish):
                        publish(None, "Test Selection verified PSU disconnect")
                    else:
                        worker.psu_inst = None
            except Exception as exc:
                print(f"[DISCONNECT] Verified PSU handle close failed: {exc}")
        if worker is not None:
            if getattr(worker, "psu_inst", None) is owner_handle:
                worker.psu_inst = None
            status = getattr(worker, "device_status", None)
            if isinstance(status, dict):
                status["PSU (Power Supply)"] = False
                status["Microcontroller"] = False
        if monitor is not None:
            for key, message in (("psu", "Operator disconnected from test selection"),
                                 ("istj", "ISTJ state reset for reconnection")):
                monitor.registry.mark_disconnected(key, message, clear_handle=True)
            if monitor._worker is not None:
                monitor._worker.psu_inst = None
                status = getattr(monitor._worker, "device_status", None)
                if isinstance(status, dict):
                    status["PSU (Power Supply)"] = False
                    status["Microcontroller"] = False

    def closeEvent(self, event):
        worker = self._disconnect_worker
        if worker is not None and worker.isRunning():
            print("[DISCONNECT] Ignoring window close until shutdown worker finishes")
            event.ignore()
            return
        super().closeEvent(event)
