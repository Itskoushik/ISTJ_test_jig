from PyQt5.QtWidgets import *
from PyQt5.QtCore import *
from PyQt5.QtGui import *
from core.paths import RESOURCES_DIR, CALIBRATION_LOGS_DIR, EQUIPMENT_CHECK_LOGS_DIR,SELF_TEST_REPORTS_DIR
from core.logger import Logger
from datetime import datetime, date, time
import sqlite3
import uuid
from core.excel_logger import (
    create_self_test_report, create_self_test_log, append_self_test_log,
    finalize_self_test_report,write_self_test_excel
)
# Fallback: build PDF from log_lines (same as original)
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.lib import colors
from db.db_paths import CALIBRATION_DB_PATH
from db.db_paths import EXCEL_TEMPLATE_CALIBRATION, EXCEL_TEMPLATE_CALIBRATION_RACK1
from screens.test_reports_screen import TestReportsScreen
from core.calibration_report import generate_and_print_calibration_report, CalibrationReportError   
from tests import self_audio_analyser,self_istj,self_dmm,self_oscilloscope,self_psu,self_ethernet,self_rs232,self_rs422
from threading import Event, Lock
from dialogs.OperatorInfoPopup import OperatorInfoPopup
from psu.psu_automation import PSUAutomation
from psu.self_test_psu_host import SelfTestPSUHost
from psu.psu_helpers import turn_off_psu_channel
import time as _time
from pathlib import Path 
from screens.test_reports_screen import TestReportsScreen, EmptyStateDialog
from devices.device_types import DeviceType
# after
from devices.oscilloscope_connection import OscilloscopeConnection
from core.stm32_commands import STM32RelayController, RelayStateTracker
from core.relay_state_tracker import RelayStateTracker as SharedRelayStateTracker
from core.test_abort import TestAbortRequested
from core.navigation import navigate_screen
from core.crash_diagnostics import event as crash_event, begin_test_run, end_test_run, track_worker
_DEVICE_REPORT_NAME_MAP = {
    "PSU (Power Supply)":       "PSU_POWER_SUPPLY",
    "Audio Analyzer":           "AUDIO_ANALYZER",
    "Microcontroller":          "ISTJ_CONTROLLER",
    "DMM (Digital Multimeter)": "DMM_DIGITAL_MULTIMETER",
    "Oscilloscope":              "OSCILLOSCOPE",
    "Ethernet":                  "ETHERNET",
    "RS232":                     "RS232",
    "RS422":                     "RS422",
}
class _EquipmentLeaveCleanupThread(QThread):
    """Quiesce refresh, test workers, and Device Monitor listeners off the GUI thread."""
    completed = pyqtSignal(bool, str, object)
    def __init__(self, refresh_thread, monitor, active_dialogs, started_at, parent=None,
                 psu_owner=None, psu_lock=None, psu_handle=None):
        super().__init__(parent)
        self.refresh_thread = refresh_thread
        self.monitor = monitor
        self.active_dialogs = list(active_dialogs)
        self.started_at = started_at
        self.psu_owner = psu_owner
        self.psu_lock = psu_lock
        self.psu_handle = psu_handle
    def _stage(self, name):
        elapsed = (_time.perf_counter() - self.started_at) * 1000.0
        print(f"[NAV] {name}; elapsed_ms={elapsed:.1f}")
    def run(self):
        try:
            refresh = self.refresh_thread
            if refresh is not None:
                if not refresh.wait(10000):
                    raise TimeoutError("Self Test refresh worker did not stop within 10 seconds")
            self._stage("Refresh worker stopped")
            for dialog in self.active_dialogs:
                worker = getattr(dialog, "_worker", None)
                if worker is not None and not worker.wait(15000):
                    raise TimeoutError("Self Test worker did not stop within 15 seconds")
                cleanup_event = getattr(dialog, "_abort_cleanup_event", None)
                if (getattr(dialog, "_abort_requested", False)
                        and cleanup_event is not None
                        and not cleanup_event.wait(30000)):
                    raise TimeoutError("Self Test relay cleanup did not finish within 30 seconds")
            monitor = self.monitor
            if monitor is not None:
                pause_monitor = getattr(monitor, "pause_equipment_monitoring", None)
                if callable(pause_monitor):
                    if not pause_monitor():
                        raise RuntimeError("Device Monitor polling/recovery did not stop")
                else:
                    # Compatibility for lightweight monitor adapters used by
                    # older callers and tests.
                    stop_slot = (
                        "_stop_presence_monitoring_on_owner"
                        if hasattr(monitor, "_stop_presence_monitoring_on_owner")
                        else "_stop_reconnect_timer_on_owner"
                    )
                    if not monitor._invoke_timer_owner(stop_slot):
                        raise RuntimeError("Device Monitor polling did not stop")
                deadline = _time.monotonic() + 5.0
                for name, job in tuple(getattr(monitor, "_reconnect_jobs", {}).items()):
                    remaining_ms = max(0, int((deadline - _time.monotonic()) * 1000))
                    if job.isRunning() and not job.wait(remaining_ms):
                        raise TimeoutError(
                            f"Device Monitor {name} recovery did not cancel within 5 seconds"
                        )
                for listener in tuple(getattr(monitor, "_listeners", ())):
                    listener.stop()
                for listener in tuple(getattr(monitor, "_listeners", ())):
                    if not listener.wait(5000):
                        raise TimeoutError(
                            f"Device Monitor {listener.device_type} listener did not stop within 5 seconds"
                        )
                for dtype in (DeviceType.PSU, DeviceType.MCU):
                    if monitor._remove_dead_listener(dtype) is False:
                        raise TimeoutError(f"Device Monitor {dtype} listener could not be released")
                for listener in tuple(getattr(monitor, "_listeners", ())):
                    if not listener.pause(timeout=5.0):
                        raise TimeoutError(
                            f"Device Monitor {listener.device_type} listener did not pause"
                        )
            self._stage("Device Monitor listeners quiesced")
            if self.psu_owner is not None or self.psu_handle is not None:
                from psu.psu_transactions import disable_all_psu_channel_ocp
                disable_all_psu_channel_ocp(
                    self.psu_owner, self.psu_lock, self.psu_handle,
                    diagnostic=print,
                )
                self._stage("PSU OCP disabled and verified on CH1/CH2/CH3")
            self.completed.emit(True, "", self)
        except Exception as exc:
            self.completed.emit(False, f"{type(exc).__name__}: {exc}", self)
def _report_name(device_name: str) -> str:
    return _DEVICE_REPORT_NAME_MAP.get(device_name, device_name)
class CalibrationDB:
    def __init__(self, db_path=CALIBRATION_DB_PATH):
        self.conn = sqlite3.connect(db_path)
        self.create_table()
    def create_table(self):
        cursor = self.conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS calibration (
                device_name TEXT PRIMARY KEY,
                last_date TEXT,
                due_date TEXT,
                last_test TEXT
            )
        """)
        self.conn.commit()
        # Migrate existing DB that lacks the column
        try:
            cursor.execute("ALTER TABLE calibration ADD COLUMN last_test TEXT")
            self.conn.commit()
        except Exception:
            pass   # column already exists — safe to ignore
    def get_all(self):
        cursor = self.conn.cursor()
        cursor.execute("SELECT device_name, last_date, due_date, last_test FROM calibration")
        rows = cursor.fetchall()
        data = {}
        for device, last, due, last_test in rows:
            try:
                last_d = date.fromisoformat(last) if last else None
                due_d  = date.fromisoformat(due) if due else None
            except ValueError:
                last_d = None
                due_d  = None
            data[device] = {
                "last": last_d,
                "due": due_d,
                "last_test": last_test or None
            }
        return data
    def upsert(self, device_name, last_date, due_date):
        cursor = self.conn.cursor()
        cursor.execute("""
            INSERT INTO calibration (device_name, last_date, due_date)
            VALUES (?, ?, ?)
            ON CONFLICT(device_name) DO UPDATE SET
                last_date=excluded.last_date,
                due_date=excluded.due_date
        """, (device_name, last_date.isoformat(), due_date.isoformat()))
        self.conn.commit()
    def upsert_last_test(self, device_name: str, last_test: str):
        """Save the last self-test timestamp for a device."""
        cursor = self.conn.cursor()
        cursor.execute("""
            INSERT INTO calibration (device_name, last_date, due_date, last_test)
            VALUES (?, '', '', ?)
            ON CONFLICT(device_name) DO UPDATE SET
                last_test=excluded.last_test
        """, (device_name, last_test))
        self.conn.commit()
def _add_one_year(d: date) -> date:
    try:
        return d.replace(year=d.year + 1)
    except ValueError:
        return d.replace(year=d.year + 1, day=28)
    
# Devices that have no calibration. Their card shows NA and the Last/Due
# buttons are disabled, so no calibration date can ever be set for them.
_NO_CALIBRATION_DEVICES = {"ISTJ CONTROLLER"}
# Hard-coded rack choice for this installation: set to 1 or 2 as needed.
ACTIVE_RACK = 1
class EquipmentSelfCheckScreen(QMainWindow):
    """
    Equipment Self Check Screen - displays device connectivity and self-test status.
    Opens as a separate page from TestSelectionScreen.
    Visually matches the provided reference image with HAL color palette.
    """
    return_to_test_selection = pyqtSignal()
    def __init__(self, device_status: dict, monitor=None):
        super().__init__()
        crash_event("SCREEN_CREATED", screen=self, screen_kind="EquipmentSelfCheckScreen",
                    registry=getattr(monitor, "registry", None))
        self.destroyed.connect(lambda _obj=None, name="EquipmentSelfCheckScreen", sid=hex(id(self)):
                               crash_event("SCREEN_DESTROYED", screen_kind=name, screen_id=sid))
        self._monitor = monitor
        self._nav_cleanup_done = False
        self._leave_requested = False
        self._leave_cleanup_thread = None
        self._leave_selection_screen = None
        self._nav_started_at = None
        # device_status is now already the authoritative post-scan snapshot
        # built by HALApplication.show_equipment_self_check() from
        # worker.device_status, after DeviceMonitor.refresh_for_self_test()
        # ran a real validate-or-discover pass. No bool()-of-object overlay
        # here anymore — that pattern is exactly what let a dead-but-non-None
        # VISA handle read as "Connected" in the UI.
        self.device_status = dict(device_status)
        # Rack 1 keeps the existing DB; Rack 2 stores dates separately.
        self.active_rack = ACTIVE_RACK
        calibration_db_path = (
            CALIBRATION_DB_PATH
            if self.active_rack == 1
            else CALIBRATION_DB_PATH.with_name(f"calibration_rack{self.active_rack}.db")
        )
        self.db = CalibrationDB(calibration_db_path)
        self._disconnect_popup_shown: set = set()
        self._active_self_test_dialogs = []
        self._equipment_test_active = False
        self._equipment_test_generation = 0
        self._equipment_test_finalizing = False
        self._deferred_device_status = {}
        self._equipment_test_status_lock = Lock()
        self._deferred_self_test_cleanup_errors = []
        _today = date.today()
        #rack 1
        default_data = {
            "PSU (POWER SUPPLY)":       {"last": date(2026, 9, 10),  "due": date(2027, 9, 10)},   # DP832
            "AUDIO ANALYSER":           {"last": date(2026, 2, 3),  "due": date(2027, 2, 3)},   # APX525B
            "DMM (DIGITAL MULTIMETER)": {"last": date(2026, 9, 10),  "due": date(2027, 9, 10)},   # DM3068
            "OSCILLOSCOPE":             {"last": date(2026, 10, 22),  "due": date(2027, 10, 22)},   # TBS1072C
        }
        #rack 2
        default_data_2 = {
            "PSU (POWER SUPPLY)":       {"last": date(2026, 3, 19),  "due": date(2027, 3, 19)},   # DP832
            "AUDIO ANALYSER":           {"last": date(2026, 7, 15),  "due": date(2027, 7, 15)},   # APX525B
            "DMM (DIGITAL MULTIMETER)": {"last": date(2026, 3, 18),  "due": date(2027, 3, 18)},   # DM3068
            "OSCILLOSCOPE":             {"last": date(2026, 1, 28),  "due": date(2027, 1, 28)},   # TBS1072C
        }
        # Load from DB
        self.calibration_data = self.db.get_all()
        self.last_test_times = {
            name: data["last_test"]
            for name, data in self.calibration_data.items()
            if data.get("last_test")
        }  # device_name -> "YYYY-MM-DD HH:MM" string
        # If DB empty → seed defaults
        rack_default_data = default_data if self.active_rack == 1 else default_data_2
        if not self.calibration_data:
            for device, dates in rack_default_data.items():
                self.db.upsert(device, dates["last"], dates["due"])
            self.calibration_data = rack_default_data
        self.setWindowTitle("HAL - Equipment Self Check")
        self.setWindowIcon(QIcon(str(RESOURCES_DIR / "istj.png")))
        from core.screen_utils import responsive_size
        self.setMinimumSize(responsive_size(0.55, 0.6, min_w=900, min_h=650))
        self.setStyleSheet("background-color: #f5f5f5;")
        # BEFORE: showMaximized() was called here, before any widget existed,
        #         so a maximized blank white window could be exposed while the
        #         rest of __init__ was still building the UI.
        # AFTER:  the screen is never shown from its constructor. The caller
        #         (HALApplication.show_equipment_self_check) shows it only
        #         once construction has fully completed.
        self.logger = Logger(EQUIPMENT_CHECK_LOGS_DIR / f"equipment_check_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log")
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(20, 16, 20, 16)
        main_layout.setSpacing(20)

        # =====================================================================
        # HEADER BAR – Logo, Title, Status Badge, Back Button
        # =====================================================================
        header_frame = QFrame()
        header_frame.setStyleSheet("""
            QFrame {
                background-color: #ffffff;
                border-bottom: 1px solid #e0e0e0;
                border-radius: 0px;
            }
        """)
        header_frame.setFixedHeight(70)

        header_layout = QHBoxLayout(header_frame)
        header_layout.setContentsMargins(20, 10, 20, 10)
        header_layout.setSpacing(20)
        header_layout.setAlignment(Qt.AlignVCenter)

        # Back Button (LEFT)
        back_btn = QPushButton("← Back")
        back_btn.setMinimumHeight(40)
        back_btn.setMinimumWidth(120)
        back_btn.setMaximumWidth(120)
        back_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        back_btn.setFont(QFont("Arial", 9, QFont.Bold))
        back_btn.setStyleSheet("""
            QPushButton {
                background-color: #fbc02d;
                color: #000000;
                border: none;
                border-radius: 4px;
                padding: 8px 12px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #f9a825;
            }
            QPushButton:pressed {
                background-color: #f57f17;
            }
        """)
        back_btn.clicked.connect(self.on_back_clicked)
        header_layout.addWidget(back_btn, 0, Qt.AlignLeft | Qt.AlignVCenter)

        # Logo + Title (CENTER-LEFT)
        logo_label = QLabel()
        logo_pixmap = QPixmap(str(RESOURCES_DIR / "hal_logo.png"))
        if logo_pixmap.isNull():
            logo_pixmap = QPixmap(80, 40)
            logo_pixmap.fill(QColor("#1a5da8"))
        else:
            logo_pixmap = logo_pixmap.scaledToWidth(80, Qt.SmoothTransformation)
        logo_label.setPixmap(logo_pixmap)
        logo_label.setAlignment(Qt.AlignCenter)
        logo_label.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        header_layout.addWidget(logo_label, 0, Qt.AlignLeft | Qt.AlignVCenter)

        title_label = QLabel("Equipment Self Check")
        title_label.setFont(QFont("Arial", 14, QFont.Bold))
        title_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        title_label.setStyleSheet("color: #1a1a1a; background-color: transparent; border: none; padding: 0px;")
        header_layout.addWidget(title_label, 0, Qt.AlignLeft | Qt.AlignVCenter)

        header_layout.addStretch()

        # Print Calibration Report button (CENTER-RIGHT, before status badge)
        print_cal_btn = QPushButton("  Print Calibration Report")
        print_cal_btn.setMinimumHeight(40)
        print_cal_btn.setFont(QFont("Arial", 9, QFont.Bold))
        print_cal_btn.setCursor(Qt.PointingHandCursor)
        printer_icon_path = RESOURCES_DIR / "printer.png"
        if printer_icon_path.exists():
            print_cal_btn.setIcon(QIcon(str(printer_icon_path)))
            print_cal_btn.setIconSize(QSize(18, 18))
        print_cal_btn.setStyleSheet("""
            QPushButton {
                background-color: #ffffff;
                color: #1a5da8;
                border: 1.5px solid #1a5da8;
                border-radius: 4px;
                padding: 8px 14px;
            }
            QPushButton:hover {
                background-color: #e8f0fe;
            }
            QPushButton:pressed {
                background-color: #d2e3fc;
            }
        """)
        print_cal_btn.clicked.connect(self.on_print_calibration_report)
        header_layout.addWidget(print_cal_btn, 0, Qt.AlignRight | Qt.AlignVCenter)

        # Status Badge (CENTER-RIGHT) – Green "All Devices Detected"
        all_ok = all(self.device_status.values())   # compute once here, early
        badge_color = "#4caf50" if all_ok else "#d32f2f"
        badge_bg = "#e8f5e9" if all_ok else "#ffebee"
        status_badge = QFrame()
        status_badge.setStyleSheet(f"""
            QFrame {{
                background-color: {badge_bg};
                border: 1px solid {badge_color};
                border-radius: 4px;
                padding: 0px;
            }}
        """)
        status_badge.setObjectName("header_status_badge")
        
        status_badge.setFixedHeight(36)
        badge_layout = QHBoxLayout(status_badge)
        badge_layout.setContentsMargins(12, 0, 12, 0)
        badge_layout.setSpacing(8)

        status_dot = QLabel("●")
        status_dot.setFont(QFont("Arial", 12))
        status_dot.setStyleSheet(f"color: {badge_color}; background-color: transparent; border: none;")
        status_dot.setAlignment(Qt.AlignCenter)
        status_dot.setObjectName("header_status_dot")
        badge_layout.addWidget(status_dot, 0, Qt.AlignVCenter)

        status_text = QLabel(
            "All Devices Detected" if all_ok else "Some Devices Not Detected"
        )
        status_dot.setStyleSheet(f"color: {badge_color}; border: none;")

        status_text.setFont(QFont("Arial", 10, QFont.Bold))
        status_text.setAlignment(Qt.AlignCenter | Qt.AlignVCenter)
        status_text.setStyleSheet(
            f"color: {badge_color}; background-color: transparent; border: none; letter-spacing: 0.2px;"
        )
        status_text.setObjectName("header_status_text")
        badge_layout.addWidget(status_text, 1, Qt.AlignVCenter)

        header_layout.addWidget(status_badge, 0, Qt.AlignRight | Qt.AlignVCenter)

        main_layout.addWidget(header_frame, 0)

        # =====================================================================
        # SCROLLABLE CONTENT AREA
        # =====================================================================
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll_area.setStyleSheet("""
            QScrollArea {
                border: none;
                background-color: #f5f5f5;
            }
            QScrollBar:vertical {
                width: 8px;
                background-color: #f5f5f5;
            }
            QScrollBar::handle:vertical {
                background-color: #c0c0c0;
                border-radius: 4px;
                min-height: 40px;
            }
            QScrollBar::handle:vertical:hover {
                background-color: #a0a0a0;
            }
        """)

        scroll_widget = QWidget()
        scroll_widget.setStyleSheet("background-color: #f5f5f5;")
        scroll_layout = QVBoxLayout(scroll_widget)
        scroll_layout.setContentsMargins(0, 0, 0, 0)
        scroll_layout.setSpacing(0)

        # =====================================================================
        # DEVICE CARDS LAYOUT – Strict 3-column grid with centered second row
        # =====================================================================
        cards_container = QWidget()
        cards_layout = QVBoxLayout(cards_container)
        cards_layout.setContentsMargins(0, 0, 0, 0)
        cards_layout.setSpacing(0)

        # Define device data
        devices = [
            {
                "name": "PSU (POWER SUPPLY)",
                "key":  "PSU (Power Supply)",
                "port": "USB",
                "connected": self.device_status.get("PSU (Power Supply)", False),
            },
            {
                "name": "AUDIO ANALYSER",
                "key":  "Audio Analyzer",
                "port": "APX | DLL",
                "connected": self.device_status.get("Audio Analyzer", False),
            },
            {
                "name": "ISTJ CONTROLLER",
                "key":  "Microcontroller",
                "port": "COM",
                "connected": self.device_status.get("Microcontroller", False),
            },
            {
                "name": "DMM (DIGITAL MULTIMETER)",
                "key":  "DMM (Digital Multimeter)",
                "port": "USB",
                "connected": self.device_status.get("DMM (Digital Multimeter)", False),
            },
            {
                "name": "OSCILLOSCOPE",
                "key":  "Oscilloscope",
                "port": "USB",
                "connected": self.device_status.get("Oscilloscope", False),
            },
        ]


        # ===== ROW 1: PSU, Audio Analyzer, ISTJ =====
        row1_layout = QHBoxLayout()
        row1_layout.setContentsMargins(0, 0, 0, 0)
        row1_layout.setSpacing(20)
        for idx in range(3):
            card = self._create_device_card(devices[idx])
            row1_layout.addWidget(card, 1)
        cards_layout.addLayout(row1_layout)
        cards_layout.addSpacing(20)

        # ===== ROW 2: DMM, Oscilloscope + merged ETH/RS card =====
        row2_layout = QHBoxLayout()
        row2_layout.setContentsMargins(0, 0, 0, 0)
        row2_layout.setSpacing(20)
        for idx in range(3, 5):   # DMM, Oscilloscope only
            card = self._create_device_card(devices[idx])
            row2_layout.addWidget(card, 1)
        # Merged Ethernet/RS232/RS422 card
        merged_card = self._create_merged_interface_card()
        row2_layout.addWidget(merged_card, 1)
        cards_layout.addLayout(row2_layout)
        cards_layout.addStretch()

        scroll_layout.addWidget(cards_container)
        scroll_area.setWidget(scroll_widget)
        main_layout.addWidget(scroll_area, 1)

        # =====================================================================
        # BOTTOM ACTION BUTTONS – 2 centered buttons with equal width
        # =====================================================================
        bottom_layout = QHBoxLayout()
        bottom_layout.setContentsMargins(0, 0, 0, 0)
        bottom_layout.setSpacing(12)
        bottom_layout.addStretch()

        run_all_btn = QPushButton("Run All Self Tests")
        run_all_btn.setObjectName("run_all_btn")
        run_all_btn.setMinimumHeight(44)
        run_all_btn.setMinimumWidth(260)
        run_all_btn.setMaximumWidth(260)
        run_all_btn.setFont(QFont("Arial", 10, QFont.Bold))
        run_all_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        run_all_btn.setStyleSheet("""
            QPushButton {
                background-color: #2e7d32;
                color: white;
                border: none;
                border-radius: 4px;
                padding: 10px 16px;
                font-weight: bold;
                letter-spacing: 0.3px;
            }
            QPushButton:hover {
                background-color: #1b5e20;
            }
            QPushButton:pressed {
                background-color: #0d3f1f;
            }
        """)
        run_all_btn.clicked.connect(self.on_run_all_self_tests)
        bottom_layout.addWidget(run_all_btn)

        generate_report_btn = QPushButton("View Reports")
        generate_report_btn.setMinimumHeight(44)
        generate_report_btn.setMinimumWidth(260)
        generate_report_btn.setMaximumWidth(260)
        generate_report_btn.setFont(QFont("Arial", 10, QFont.Bold))
        generate_report_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        generate_report_btn.setStyleSheet("""
            QPushButton {
                background-color: #1976d2;
                color: white;
                border: none;
                border-radius: 4px;
                padding: 10px 16px;
                font-weight: bold;
                letter-spacing: 0.3px;
            }
            QPushButton:hover {
                background-color: #1565c0;
            }
            QPushButton:pressed {
                background-color: #1054b8;
            }
        """)
        generate_report_btn.clicked.connect(self.on_view_reports)
        bottom_layout.addWidget(generate_report_btn)

        bottom_layout.addStretch()

        main_layout.addLayout(bottom_layout, 0)
        
    
    def _create_merged_interface_card(self) -> QFrame:
        """
        Single card for Ethernet / RS232 / RS422 with radio-button switcher.
        No calibration section. Run Self Test enabled based on connection status.
        """
        interfaces = [
            {
                "name": "ETHERNET",
                "port": "LAN | RJ45",
                "icon": "ethernet.jpeg",
                "connected": self.device_status.get("Ethernet", False),
            },
            {
                "name": "RS422",
                "port": "COM | Serial",
                "icon": "rs422.jpeg",
                "connected": self.device_status.get("RS422", False),
            },
            {
                "name": "RS232",
                "port": "COM | Serial",
                "icon": "rs232.jpeg",
                "connected": self.device_status.get("RS232", False),
            },
        ]

        card = QFrame()
        card.setStyleSheet("""
            QFrame {
                background-color: #ffffff;
                border: 1px solid #e0e0e0;
                border-radius: 6px;
                padding: 0px;
            }
        """)
        card.setMinimumHeight(340)
        card.setMaximumHeight(340)
        card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        # ── Icon + Name row (horizontal, matches other cards) ─────────────
        icon_name_row = QHBoxLayout()
        icon_name_row.setContentsMargins(0, 0, 0, 0)
        icon_name_row.setSpacing(12)

        icon_label = QLabel()
        icon_label.setFixedSize(56, 56)
        icon_label.setAlignment(Qt.AlignCenter)
        icon_label.setStyleSheet("background:transparent; border:none;")
        icon_name_row.addWidget(icon_label, 0, Qt.AlignLeft | Qt.AlignVCenter)

        name_label = QLabel()
        name_label.setFont(QFont("Arial", 12, QFont.Bold))
        name_label.setFixedHeight(24)
        name_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        name_label.setStyleSheet("color:#1a1a1a; background:transparent; border:none;")
        icon_name_row.addWidget(name_label, 1, Qt.AlignLeft | Qt.AlignVCenter)

        layout.addLayout(icon_name_row)

        # ── Status dot + text ─────────────────────────────────────────────
        status_row = QHBoxLayout()
        status_row.setSpacing(6)
        status_row.setContentsMargins(0, 0, 0, 0)
        dot_lbl = QLabel("●")
        dot_lbl.setFont(QFont("Arial", 10))
        dot_lbl.setFixedWidth(14)
        dot_lbl.setStyleSheet("border:none; background:transparent;")
        status_lbl = QLabel()
        status_lbl.setFont(QFont("Arial", 10))
        status_lbl.setStyleSheet("border:none; background:transparent;")
        status_row.addWidget(dot_lbl)
        status_row.addWidget(status_lbl, 1)
        layout.addLayout(status_row)

        # ── Port label ────────────────────────────────────────────────────
        port_lbl = QLabel()
        port_lbl.setFont(QFont("Arial", 10))
        port_lbl.setStyleSheet("color:#666666; background:transparent; border:none;")
        layout.addWidget(port_lbl)

        # ── Last test label ───────────────────────────────────────────────
        last_test_lbl = QLabel("🕐  Last Test: Never")
        last_test_lbl.setFont(QFont("Arial", 9, QFont.Bold))
        last_test_lbl.setStyleSheet("""
            QLabel {
                color: #e65100;
                background-color: #fff3e0;
                border: 1px solid #ffb74d;
                border-radius: 4px;
                padding: 4px 10px;
            }
        """)
        layout.addWidget(last_test_lbl)

        layout.addStretch()

        # ── Radio button row – truly centered via wrapper widget ──────────
        btn_group = QButtonGroup(card)
        radios = []

        radio_wrapper = QWidget()
        radio_wrapper.setStyleSheet("background:transparent; border:none;")
        radio_inner = QHBoxLayout(radio_wrapper)
        radio_inner.setContentsMargins(0, 6, 0, 6)
        radio_inner.setSpacing(20)
        radio_inner.setAlignment(Qt.AlignHCenter)

        for i, iface in enumerate(interfaces):
            rb = QRadioButton(iface["name"])
            rb.setFont(QFont("Arial", 10, QFont.Bold))
            rb.setStyleSheet("""
                QRadioButton { color:#1a1a1a; background:transparent; border:none; spacing:6px; }
                QRadioButton::indicator { width:16px; height:16px; }
                QRadioButton::indicator:checked { border:2px solid #1a5da8; border-radius:8px; background:#1a5da8; }
                QRadioButton::indicator:unchecked { border:2px solid #aaaaaa; border-radius:8px; background:white; }
            """)
            btn_group.addButton(rb, i)
            radio_inner.addWidget(rb)
            radios.append(rb)

        layout.addWidget(radio_wrapper, 0, Qt.AlignHCenter)

        # ── Run Self Test button ───────────────────────────────────────────
        run_btn = QPushButton("Run Self Test")
        run_btn.setObjectName("run_btn_merged_interface")
        run_btn.setMinimumHeight(40)
        run_btn.setFont(QFont("Arial", 10, QFont.Bold))
        run_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        run_row = QHBoxLayout()
        run_row.setContentsMargins(0, 0, 0, 0)
        run_row.setSpacing(8)
        run_row.addWidget(run_btn, 1)
        layout.addLayout(run_row)

        # Tracks which interface is currently shown, so a test that finishes
        # after the user has switched radios doesn't stomp the wrong label.
        current_iface = {"name": interfaces[0]["name"]}

        # ── Update function called on radio switch ────────────────────────
        def update_card(idx):
            iface = interfaces[idx]
            current_iface["name"] = iface["name"]

            # Icon
            pix = QPixmap(str(RESOURCES_DIR / iface["icon"]))
            if not pix.isNull():
                icon_label.setPixmap(pix.scaled(56, 56, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            else:
                icon_label.clear()

            # Name
            name_label.setText(iface["name"])

            # Status
            dot_lbl.setVisible(False)
            status_lbl.setVisible(False)

            # Port
            port_lbl.setText(iface["port"])


            # Last test
            lt = self.last_test_times.get(iface["name"])
            if lt:
                last_test_lbl.setText(f"🕐  Last Test: {lt}")
                last_test_lbl.setStyleSheet("""
                    QLabel {
                        color: #2e7d32; background-color: #e8f5e9;
                        border: 1px solid #81c784; border-radius: 4px; padding: 4px 10px;
                    }
                """)
            else:
                last_test_lbl.setText("🕐  Last Test: Never")
                last_test_lbl.setStyleSheet("""
                    QLabel {
                        color: #e65100; background-color: #fff3e0;
                        border: 1px solid #ffb74d; border-radius: 4px; padding: 4px 10px;
                    }
                """)

            # Reconnection and radio changes cannot unlock the merged action during a test.
            run_btn.setStyleSheet("""
                QPushButton {
                    background-color: #1a5da8; color: white;
                    border: none; border-radius: 3px;
                    padding: 6px 12px; font-weight: bold;
                }
                QPushButton:hover { background-color: #154a8a; }
                QPushButton:pressed { background-color: #0f3860; }
            """)
            if self._equipment_test_active:
                run_btn.setStyleSheet(run_btn.styleSheet() + self._RUN_LOCK_DISABLED_QSS)
            run_btn.setEnabled(not self._equipment_test_active)

            # Rewire run button to current interface
            try:
                run_btn.clicked.disconnect()
            except Exception:
                pass
            run_btn.clicked.connect(lambda: self._on_merged_self_test(
                iface["name"], last_test_lbl, current_iface
            ))

        # Wire radios
        for i, rb in enumerate(radios):
            rb.toggled.connect(lambda checked, idx=i: update_card(idx) if checked else None)

        # Default: first radio selected
        radios[0].setChecked(True)
        update_card(0)

        return card

    def _on_merged_self_test(self, device_name: str, last_test_lbl: QLabel, current_iface: dict = None):
        """Run self test for a merged interface card device."""
        # Block double-clicks / a second test while one is already open.
        if self._equipment_test_active or self._active_self_test_dialogs:
            return
        generation = self._begin_equipment_test_lifecycle()
        if generation is None:
            return
        if device_name in ("RS232", "RS422"):
            try:
                dialog = SerialTerminalDialog(device_name, self)
            except Exception:
                self._cancel_equipment_test_start(generation)
                raise
            self._track_self_test_dialog(dialog)

            def _on_finished(result):
                now_str = datetime.now().strftime("%d-%m-%Y %H:%M")
                self.last_test_times[device_name] = now_str
                self.db.upsert_last_test(device_name, now_str)
                # Only touch the visible label if this device is still selected —
                # otherwise we'd overwrite whatever interface the operator has
                # since switched to.
                if current_iface is None or current_iface.get("name") == device_name:
                    last_test_lbl.setText(f"🕐  Last Test: {now_str}")
                if dialog in self._active_self_test_dialogs:
                    self._active_self_test_dialogs.remove(dialog)

            dialog.finished.connect(_on_finished)
            dialog.show()
            return
        # ── NEW: dedicated Ethernet self-test dialog ────────────────────────
        if device_name == "ETHERNET":
            from tests.self_ethernet import EthernetTestDialog

            try:
                report_path = create_self_test_report(_report_name(device_name))
            except Exception as e:
                report_path = None
                print(f"[ETHERNET] report setup failed (non-fatal): {e}")

            try:
                dialog = EthernetTestDialog(self, report_path=report_path)
            except Exception:
                self._cancel_equipment_test_start(generation)
                raise
            self._track_self_test_dialog(dialog)

            def _on_finished(result):
                if result:   # ← only stamp "last test" if a ping actually ran
                    now_str = datetime.now().strftime("%d-%m-%Y %H:%M")
                    self.last_test_times[device_name] = now_str
                    self.db.upsert_last_test(device_name, now_str)
                    # Only touch the visible label if this device is still selected —
                    # otherwise we'd overwrite whatever interface the operator has
                    # since switched to.
                    if current_iface is None or current_iface.get("name") == device_name:
                        last_test_lbl.setText(f"🕐  Last Test: {now_str}")
                        if dialog.test_result == "PASS":
                            last_test_lbl.setStyleSheet("""
                                QLabel {
                                    color: #2e7d32; background-color: #e8f5e9;
                                    border: 1px solid #81c784; border-radius: 4px; padding: 4px 10px;
                                }
                            """)
                        else:
                            last_test_lbl.setStyleSheet("""
                                QLabel {
                                    color: #c62828; background-color: #ffebee;
                                    border: 1px solid #ef9a9a; border-radius: 4px; padding: 4px 10px;
                                }
                            """)
                if dialog in self._active_self_test_dialogs:
                    self._active_self_test_dialogs.remove(dialog)

            dialog.finished.connect(_on_finished)
            dialog.show()
            dialog.raise_()
            dialog.activateWindow()
            return
        try:
            dialog = SelfTestDialog(device_name, self)
        except Exception:
            self._cancel_equipment_test_start(generation)
            raise
        self._track_self_test_dialog(dialog)

        def _on_finished(result):
            if result:
                now_str = datetime.now().strftime("%d-%m-%Y %H:%M")
                self.last_test_times[device_name] = now_str
                self.db.upsert_last_test(device_name, now_str)
                last_test_lbl.setText(f"🕐  Last Test: {now_str}")
                if dialog.test_result == "PASS":
                    last_test_lbl.setStyleSheet("""
                        QLabel {
                            color: #2e7d32; background-color: #e8f5e9;
                            border: 1px solid #81c784; border-radius: 4px; padding: 4px 10px;
                        }
                    """)
                else:
                    last_test_lbl.setStyleSheet("""
                        QLabel {
                            color: #c62828; background-color: #ffebee;
                            border: 1px solid #ef9a9a; border-radius: 4px; padding: 4px 10px;
                        }
                    """)
            if dialog in self._active_self_test_dialogs:
                self._active_self_test_dialogs.remove(dialog)

        dialog.finished.connect(_on_finished)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
    
    
    def _refresh_header_badge(self):
        """Recompute and repaint the header 'All Devices Detected' badge."""
        all_ok = all(self.device_status.values())
        badge_color = "#4caf50" if all_ok else "#d32f2f"
        badge_bg = "#e8f5e9" if all_ok else "#ffebee"

        badge = self.findChild(QFrame, "header_status_badge")
        dot   = self.findChild(QLabel, "header_status_dot")
        txt   = self.findChild(QLabel, "header_status_text")

        if badge:
            badge.setStyleSheet(f"""
                QFrame {{
                    background-color: {badge_bg};
                    border: 1px solid {badge_color};
                    border-radius: 4px;
                    padding: 0px;
                }}
            """)
        if dot:
            dot.setStyleSheet(f"color: {badge_color}; border: none;")
        if txt:
            txt.setText(
                "All Devices Detected" if all_ok else "Some Devices Not Detected"
            )
            txt.setStyleSheet(
                f"color: {badge_color}; background-color: transparent; border: none; letter-spacing: 0.2px;"
            )
            
    _RUN_LOCK_DISABLED_QSS = (
        "QPushButton:disabled { background-color: #b0b0b0; color: #f0f0f0; }"
    )

    def _set_self_test_run_lock(self, locked: bool):
        """
        Locks/unlocks every 'Run Self Test' button (5 device cards, the merged
        Ethernet/RS card) plus 'Run All Self Tests'. On unlock, each device
        button returns to its real connected state, not blindly enabled.
        """
        locked = bool(locked or self._equipment_test_active)
        keys = [
            "PSU (Power Supply)",
            "Audio Analyzer",
            "Microcontroller",
            "DMM (Digital Multimeter)",
            "Oscilloscope",
        ]
        for key in keys:
            btn = self.findChild(QPushButton, f"run_btn_{key}")
            if btn is None:
                continue
            if locked:
                if ":disabled" not in btn.styleSheet():
                    btn.setStyleSheet(btn.styleSheet() + self._RUN_LOCK_DISABLED_QSS)
                btn.setEnabled(False)
            else:
                btn.setEnabled(bool(self.device_status.get(key, False)))

        for obj_name in ("run_all_btn", "run_btn_merged_interface"):
            btn = self.findChild(QPushButton, obj_name)
            if btn is None:
                continue
            if locked:
                if ":disabled" not in btn.styleSheet():
                    btn.setStyleSheet(btn.styleSheet() + self._RUN_LOCK_DISABLED_QSS)
                btn.setEnabled(False)
            else:
                btn.setEnabled(True)
        for radio in self.findChildren(QRadioButton):
            radio.setEnabled(not locked)

    def _track_self_test_dialog(self, dialog):
        """Register a running self-test dialog, lock all Run buttons, and
        auto-release the lock when that dialog finishes."""
        if not self._equipment_test_active:
            self._begin_equipment_test_lifecycle()
        generation = self._equipment_test_generation
        dialog._equipment_test_generation = generation
        self._active_self_test_dialogs.append(dialog)
        self._set_self_test_run_lock(True)
        dialog.finished.connect(
            lambda _code, d=dialog, g=generation: self._release_self_test_run_lock(d, g)
        )

    def _begin_equipment_test_lifecycle(self):
        """Claim the screen's single active-test state before creating a dialog/worker."""
        if self._equipment_test_active or self._active_self_test_dialogs:
            return None
        self._equipment_test_generation += 1
        self._equipment_test_active = True
        self._equipment_test_finalizing = False
        self._deferred_self_test_cleanup_errors.clear()
        with self._equipment_test_status_lock:
            self._deferred_device_status.clear()
        print(
            f"[SELF TEST UI] Device-status notifications suppressed: active test "
            f"generation={self._equipment_test_generation}", flush=True,
        )
        self._set_self_test_run_lock(True)
        return self._equipment_test_generation

    def _cancel_equipment_test_start(self, generation):
        """Undo the active gate when dialog construction failed before registration."""
        if (generation is not None and generation == self._equipment_test_generation
                and self._equipment_test_active and not self._active_self_test_dialogs):
            self._finish_equipment_test_lifecycle(generation)

    def _release_self_test_run_lock(self, dialog, generation=None):
        if dialog in self._active_self_test_dialogs:
            self._active_self_test_dialogs.remove(dialog)
        if not self._active_self_test_dialogs:
            generation = generation or self._equipment_test_generation
            if self._equipment_test_active and not self._equipment_test_finalizing:
                self._equipment_test_finalizing = True
                # Process already-queued monitor callbacks while the gate is still up.
                QTimer.singleShot(
                    0, lambda g=generation: self._finish_equipment_test_lifecycle(g)
                )

    def _authoritative_equipment_status_snapshot(self):
        """Build the final card snapshot from the registry/monitor after dialog close."""
        snapshot = dict(self.device_status)
        monitor = self._monitor
        registry = getattr(monitor, "registry", None) if monitor is not None else None
        registry_keys = set()
        if registry is not None:
            mapping = {
                "PSU (Power Supply)": "psu",
                "Audio Analyzer": "audio_analyzer",
                "Microcontroller": "istj",
                "DMM (Digital Multimeter)": "dmm",
                "Oscilloscope": "oscilloscope",
            }
            for ui_name, registry_name in mapping.items():
                try:
                    session = registry.get(registry_name)
                    handle = session.handle if session.connected else None
                    connected = bool(session.connected and handle is not None)
                    if registry_name == "audio_analyzer":
                        from devices.apx_analyzer import APX_SESSION_OWNER
                        owner = APX_SESSION_OWNER.snapshot()
                        connected = bool(
                            connected and owner.valid and owner.handle is handle
                        )
                    if registry_name == "istj" and connected:
                        connected = bool(getattr(handle, "is_open", False))
                    snapshot[ui_name] = connected
                    registry_keys.add(ui_name)
                except Exception as exc:
                    print(
                        f"[SELF TEST UI] Final status read failed device={ui_name}: "
                        f"{type(exc).__name__}: {exc}", flush=True,
                    )
        elif monitor is not None:
            status = getattr(getattr(monitor, "_worker", None), "device_status", None)
            if isinstance(status, dict):
                snapshot.update(status)
        with self._equipment_test_status_lock:
            for ui_name, connected in self._deferred_device_status.items():
                if ui_name not in registry_keys:
                    snapshot[ui_name] = connected
        return snapshot

    def _finish_equipment_test_lifecycle(self, generation):
        """Restore final visible states only after the execution dialog has closed."""
        if (generation != self._equipment_test_generation or self._active_self_test_dialogs
                or not self._equipment_test_active):
            return
        final_status = self._authoritative_equipment_status_snapshot()
        for ui_name, connected in final_status.items():
            self.refresh_device_status_state(ui_name, connected, _lifecycle_refresh=True)
        self.device_status.update(final_status)
        with self._equipment_test_status_lock:
            self._deferred_device_status.clear()
        self._equipment_test_active = False
        self._equipment_test_finalizing = False
        self._set_self_test_run_lock(False)
        print(
            f"[SELF TEST UI] Final device status refreshed after dialog close "
            f"generation={generation}", flush=True,
        )
        if self._deferred_self_test_cleanup_errors:
            detail = "\n".join(self._deferred_self_test_cleanup_errors)
            self._deferred_self_test_cleanup_errors.clear()
            QMessageBox.warning(self, "Self Test Cleanup Incomplete", detail)

    def _defer_device_status_update(self, ui_name, connected, source):
        """Record monitor state without painting cards or emitting connection toasts."""
        connected = bool(connected)
        with self._equipment_test_status_lock:
            self._deferred_device_status[ui_name] = connected
        print(
            f"[DEVICE RECOVERY] device={ui_name} "
            f"status={'connected' if connected else 'disconnected'} source={source}; "
            "UI status deferred until test closes", flush=True,
        )

    def _is_stale_device_status_callback(self, ui_name, connected):
        """Ignore late monitor transitions that disagree with the current registry session."""
        if self._equipment_test_active:
            return False
        registry = getattr(self._monitor, "registry", None) if self._monitor is not None else None
        mapping = {
            "PSU (Power Supply)": "psu", "Audio Analyzer": "audio_analyzer",
            "Microcontroller": "istj", "DMM (Digital Multimeter)": "dmm",
            "Oscilloscope": "oscilloscope",
        }
        registry_key = mapping.get(ui_name)
        if registry is None or registry_key is None:
            return False
        try:
            session = registry.get(registry_key)
            actual = bool(session.connected and session.handle is not None)
            if registry_key == "audio_analyzer":
                from devices.apx_analyzer import APX_SESSION_OWNER
                owner = APX_SESSION_OWNER.snapshot()
                actual = bool(actual and owner.valid and owner.handle is session.handle)
            if registry_key == "istj" and actual:
                actual = bool(getattr(session.handle, "is_open", False))
            stale = actual != bool(connected)
            if stale:
                print(
                    f"[SELF TEST UI] Ignored stale device callback device={ui_name} "
                    f"callback={'connected' if connected else 'disconnected'} "
                    f"registry={'connected' if actual else 'disconnected'} "
                    f"generation={session.generation}", flush=True,
                )
            return stale
        except Exception:
            return False

    def set_scanning_lock(self, active: bool):
        """
        Disables every 'Run Self Test' button (individual + Run All) while
        the background _SelfTestRefreshThread is still validating/
        discovering devices. Without this, an operator can launch a
        SelfTestWorker against a PSU/DMM/OSC handle the refresh thread is
        concurrently replacing or closing — this is what produced the
        VI_ERROR_IO failures and cross-thread QTimer warnings when a self
        test was started during the scan window.
        Re-enables each button according to its device's actual connected
        state once the scan completes (active=False), not unconditionally —
        a device the scan found disconnected must stay disabled.
        """
        if self._equipment_test_active:
            self._set_self_test_run_lock(True)
            return
        keys = [
            "PSU (Power Supply)",
            "Audio Analyzer",
            "Microcontroller",
            "DMM (Digital Multimeter)",
            "Oscilloscope",
        ]
        for key in keys:
            btn = self.findChild(QPushButton, f"run_btn_{key}")
            if btn is None:
                continue
            if active:
                btn.setEnabled(False)
            else:
                btn.setEnabled(bool(self.device_status.get(key, False)))

        run_all_btn = self.findChild(QPushButton, "run_all_btn")
        if run_all_btn is not None:
            run_all_btn.setEnabled(not active)

    def on_view_reports(self):
        existing = getattr(self, "_self_test_reports_screen", None)
        if existing is not None:
            try:
                if existing.isVisible():
                    existing.raise_()
                    existing.activateWindow()
                    return
            except RuntimeError:
                self._self_test_reports_screen = None
        pdf_files = list(SELF_TEST_REPORTS_DIR.glob("*.pdf"))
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
        reports_screen = TestReportsScreen(
            reports_dir=SELF_TEST_REPORTS_DIR,
            mode="self",
            filter_options=["Audio_Analyzer", "Oscilloscope", "ISTJ", "DMM", "Ethernet", "RS232", "RS422", "PSU"],
        )
        reports_screen.setWindowTitle("HAL - Self Test Reports")
        self._self_test_reports_screen = reports_screen
        reports_screen.return_to_test_selection.connect(self._on_reports_back)
        self.hide()
        reports_screen.showMaximized()

    def _on_reports_back(self):
        """Close the Reports window and restore this Equipment Self Check instance."""
        active_reports = getattr(self, "_self_test_reports_screen", None)
        if active_reports is None:
            return
        sender = self.sender()
        if sender is not None and sender is not active_reports:
            return
        active_reports.close()
        self._self_test_reports_screen = None
        self.showNormal()
        self.showMaximized()
        self.raise_()

    def on_print_calibration_report(self):
        """
        Build a fresh calibration report excel from self.calibration_data,
        convert it to PDF, and print it (OS print dialog) or open the PDF
        if printing isn't available.
        """
        self.logger.log("Print Calibration Report clicked", False)
        try:
            template_path = (
                EXCEL_TEMPLATE_CALIBRATION_RACK1
                if self.active_rack == 1
                else EXCEL_TEMPLATE_CALIBRATION
            )
            pdf_path = generate_and_print_calibration_report(
                self.calibration_data, template_path=template_path
            )
            self.logger.log(f"Calibration report ready: {pdf_path}", False)
        except CalibrationReportError as e:
            self.logger.log(f"Calibration report failed: {e}", True)
            QMessageBox.warning(
                self,
                "Print Calibration Report Failed",
                f"Could not generate or print the calibration report:\n\n{e}",
            )

    def _create_device_card(self, device: dict) -> QFrame:
        """
        Create a professional device card with device icon, connected status, port info,
        self-test result, and Run/View buttons.
        
        All cards have consistent: height, padding, border radius, and spacing.
        Device name stays on a single line.
        """
        card = QFrame()
        card.setStyleSheet("""
            QFrame {
                background-color: #ffffff;
                border: 1px solid #e0e0e0;
                border-radius: 6px;
                padding: 0px;
            }
        """)
        card.setMinimumHeight(340)  # Fixed height for consistency
        card.setMaximumHeight(340)
        card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 16, 16, 16)  # Consistent padding
        layout.setSpacing(12)
        # ===== Device Icon + Name Row =====
        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(12)
        # Device Icon (48x48 px)
        icon_label = QLabel()
        icon_label.setFixedSize(56, 56)
        icon_label.setAlignment(Qt.AlignCenter)
        icon_label.setStyleSheet("background-color: transparent; border: none; padding: 0px; margin: 0px;")
        
        # Map device names to image files
        device_icon_map = {
            "PSU (POWER SUPPLY)": "power_supply.png",
            "AUDIO ANALYSER": "audio.png",
            "ISTJ CONTROLLER": "micro.png",
            "DMM (DIGITAL MULTIMETER)": "dmm.png",
            "OSCILLOSCOPE": "oscope.png",
            "ETHERNET": "ethernet.jpeg",
            "RS232": "rs232.jpeg",
            "RS422": "rs422.jpeg",
        }
        
        icon_filename = device_icon_map.get(device["name"], "")
        if icon_filename:
            icon_path = RESOURCES_DIR / icon_filename
            icon_pixmap = QPixmap(str(icon_path))
            if not icon_pixmap.isNull():
                icon_pixmap = icon_pixmap.scaled(56, 56, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                icon_label.setPixmap(icon_pixmap)
        
        header_layout.addWidget(icon_label, 0, Qt.AlignTop | Qt.AlignLeft)
        # Device Name (Title) – Single line, no wrap
        name_label = QLabel(device["name"])
        name_label.setFont(QFont("Arial", 12, QFont.Bold))
        name_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        name_label.setStyleSheet("color: #1a1a1a; background-color: transparent; border: none; padding: 0px;")
        name_label.setWordWrap(False)  # Prevent wrapping
        name_label.setFixedHeight(24)  # Fixed height for alignment
        header_layout.addWidget(name_label, 1, Qt.AlignLeft | Qt.AlignVCenter)
        layout.addLayout(header_layout)
        # ===== Connection Status (Green dot + text) =====
        status_container = QHBoxLayout()
        status_container.setContentsMargins(0, 0, 0, 0)
        status_container.setSpacing(6)
        status_dot = QLabel("●")
        status_dot.setFont(QFont("Arial", 10))
        status_dot.setAlignment(Qt.AlignCenter)
        status_dot.setFixedWidth(12)
        status_dot.setObjectName(f"status_dot_{device['key']}")   # ← ADD
        status_container.addWidget(status_dot, 0)
        if device["connected"]:
            if device["key"] == "Audio Analyzer":
                status_text = QLabel("Connected")
                status_dot.setStyleSheet("color: #4caf50; background-color: transparent; border: none;")
                status_color = "#2e7d32"
            else:
                status_text = QLabel("Connected")
                status_dot.setStyleSheet("color: #4caf50; background-color: transparent; border: none;")
                status_color = "#2e7d32"
        else:
            status_text = QLabel("Not Connected")
            status_dot.setStyleSheet("color: #d32f2f; background-color: transparent; border: none;")
            status_color = "#d32f2f"
        status_text.setFont(QFont("Arial", 10))
        status_text.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        status_text.setStyleSheet(f"color: {status_color}; background-color: transparent; border: none;")
        status_text.setObjectName(f"status_text_{device['key']}")  # ← ADD
        status_container.addWidget(status_text, 1)
        layout.addLayout(status_container)
        # ===== Port/VISA Information =====
        port_label = QLabel(device["port"])
        port_label.setFont(QFont("Arial", 10))
        port_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        port_label.setStyleSheet("color: #666666; background-color: transparent; border: none; padding: 0px; margin: 0px;")
        layout.addWidget(port_label)
        # ===== Self-Test Result Label =====
        last_test = self.last_test_times.get(device["name"], None)
        last_test_str = f"🕐  Last Test: {last_test}" if last_test else "🕐  Last Test: Never"
        test_result = QLabel(last_test_str)
        test_result.setFont(QFont("Arial", 9, QFont.Bold))
        test_result.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        test_result.setStyleSheet("""
            QLabel {
                color: #e65100;
                background-color: #fff3e0;
                border: 1px solid #ffb74d;
                border-radius: 4px;
                padding: 4px 10px;
            }
        """)
        test_result.setObjectName(f"test_result_{device['key']}")
        layout.addWidget(test_result)
        layout.addSpacing(8)
        
        # ===== Calibration Section (Side by Side) =====
        no_calibration = device["name"] in _NO_CALIBRATION_DEVICES
        cal = self.calibration_data.get(
            device["name"],
            {
                "last": date.today(),
                "due": date.today()
            }
        )
        if no_calibration:
            # Placeholder only. It is never shown. It also protects against an
            # ISTJ row in the DB with empty dates (created by upsert_last_test).
            cal = {"last": date.today(), "due": date.today()}
        cal_layout = QHBoxLayout()
        cal_layout.setSpacing(10)
        last_lbl = QPushButton(
            "Last: NA" if no_calibration
            else f"Last: {cal['last'].strftime('%d-%m-%Y')}"
        )
        last_lbl.setFont(QFont("Arial", 9))
        last_lbl.setCursor(Qt.PointingHandCursor)
        last_lbl.setStyleSheet("""
            QPushButton {
                background:#f1f3f4;
                padding:6px 10px;
                border-radius:4px;
                color:#333;
                border: none;
            }
            QPushButton:hover { background:#e8e8e8; }
        """)
        due_btn = QPushButton(
            "Due: NA" if no_calibration
            else f"Due: {cal['due'].strftime('%d-%m-%Y')}"
        )
        due_btn.setFont(QFont("Arial", 10))
        due_btn.setCursor(Qt.PointingHandCursor)
        today = date.today()
        days_until_due = (cal['due'] - today).days
        if days_until_due < 0:
            due_style = """
                QPushButton {
                    background:#ffebee; border:1px solid #d32f2f;
                    padding:6px 10px; border-radius:4px; color:#c62828;
                }
                QPushButton:hover { background:#ffcdd2; }
            """
        elif days_until_due <= 60:
            due_style = """
                QPushButton {
                    background:#fff3e0; border:1px solid #f57c00;
                    padding:6px 10px; border-radius:4px; color:#e65100;
                }
                QPushButton:hover { background:#ffe0b2; }
            """
        else:
            due_style = """
                QPushButton {
                    background:#e8f5e9; border:1px solid #4caf50;
                    padding:6px 10px; border-radius:4px; color:#2e7d32;
                }
                QPushButton:hover { background:#c8e6c9; }
            """
        due_btn.setStyleSheet(due_style)
        if no_calibration:
            na_style = """
                QPushButton {
                    background:#eceff1; border:1px solid #cfd8dc;
                    padding:6px 10px; border-radius:4px; color:#90a4ae;
                }
            """
            last_lbl.setStyleSheet(na_style)
            due_btn.setStyleSheet(na_style)
            last_lbl.setEnabled(False)   # click does nothing, so Reset Calibration never appears
            due_btn.setEnabled(False)
            last_lbl.setCursor(Qt.ArrowCursor)
            due_btn.setCursor(Qt.ArrowCursor)
        cal_layout.addWidget(last_lbl)
        cal_layout.addWidget(due_btn)
        layout.addLayout(cal_layout)
        reset_btn = QPushButton("Reset Calibration")
        reset_btn.setObjectName("Reset Calibration")
        reset_btn.setVisible(False)
        reset_btn.setFont(QFont("Arial", 9, QFont.Bold))
        reset_btn.setStyleSheet("""
            QPushButton {
                background:#1976d2;
                color:white;
                border-radius:4px;
                padding:6px 10px;
            }
            QPushButton:hover {
                background:#1565c0;
            }
        """)
        layout.addWidget(reset_btn)
        card.installEventFilter(self)
        reset_btn.installEventFilter(self)
        last_lbl.installEventFilter(self)
        def open_calibration_menu():
            reset_btn.setVisible(not reset_btn.isVisible())
        def reset_calibration():
            dialog = CalibrationDialog(device["name"], self)
            if dialog.exec_():
                new_last = dialog.last_date.date().toPyDate()   # ← was dialog.due_date
                new_due  = _add_one_year(new_last)              # ← auto-computed
                self.calibration_data[device["name"]] = {
                    "last": new_last,
                    "due":  new_due,
                }
                self.db.upsert(device["name"], new_last, new_due)
                last_lbl.setText(f"Last: {new_last.strftime('%d-%m-%Y')}")
                due_btn.setText(f"Due: {new_due.strftime('%d-%m-%Y')}")
                reset_btn.setVisible(False)
                
                
        last_lbl.clicked.connect(open_calibration_menu)
        reset_btn.clicked.connect(reset_calibration)
        
        # ===== Action Buttons (Run Self Test + dev-mode badge) =====
        button_layout = QHBoxLayout()
        button_layout.setContentsMargins(0, 0, 0, 0)
        button_layout.setSpacing(8)
        run_btn = QPushButton("Run Self Test")
        run_btn.setObjectName(f"run_btn_{device['key']}")
        run_btn.setMinimumHeight(40)
        run_btn.setFont(QFont("Arial", 10, QFont.Bold))
        run_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        run_btn.setEnabled(True)   # ← always enabled (dev mode)
        run_btn.setEnabled(device["connected"])   # ← disabled when device not connected
        if device["connected"]:
            run_btn.setStyleSheet("""
                QPushButton {
                    background-color: #1a5da8;
                    color: white;
                    border: none;
                    border-radius: 3px;
                    padding: 6px 12px;
                    font-weight: bold;
                }
                QPushButton:hover { background-color: #154a8a; }
                QPushButton:pressed { background-color: #0f3860; }
            """)
        else:
            run_btn.setStyleSheet("""
                QPushButton {
                    background-color: #b0b0b0;
                    color: #f0f0f0;
                    border: none;
                    border-radius: 3px;
                    padding: 6px 12px;
                    font-weight: bold;
                }
            """)
        run_btn.clicked.connect(lambda: self.on_run_device_self_test(device["key"], test_result, last_test_key=device["name"]))
        button_layout.addWidget(run_btn, 1)
        layout.addLayout(button_layout)
        return card
    # Display-only override for the reconnect popup — the underlying key
    # used for device_status / findChild lookups everywhere else stays
    # "Microcontroller" unchanged, so nothing else has to be touched.
    _RECONNECT_DISPLAY_NAMES = {
        "Microcontroller": "ISTJ CONTROLLER",
    }
    def refresh_device_status_state(
        self, ui_name: str, connected: bool, *, _lifecycle_refresh: bool = False,
    ):
        """Repaint one card from the current status snapshot without a toast."""
        connected = bool(connected)
        if getattr(self, "_equipment_test_active", False) and not _lifecycle_refresh:
            self._defer_device_status_update(ui_name, connected, "status refresh")
            return
        self.device_status[ui_name] = connected
        dot = self.findChild(QLabel, f"status_dot_{ui_name}")
        text = self.findChild(QLabel, f"status_text_{ui_name}")
        run_btn = self.findChild(QPushButton, f"run_btn_{ui_name}")
        if connected:
            if ui_name == "Audio Analyzer":
                if dot:
                    dot.setStyleSheet("color: #4caf50; background-color: transparent; border: none;")
                if text:
                    text.setText("Connected")
                    text.setStyleSheet("color: #2e7d32; background-color: transparent; border: none;")
            else:
                if dot:
                    dot.setStyleSheet("color: #4caf50; background-color: transparent; border: none;")
                if text:
                    text.setText("Connected")
                    text.setStyleSheet("color: #2e7d32; background-color: transparent; border: none;")
            if run_btn:
                run_btn.setEnabled(True)
                run_btn.setStyleSheet("""
                    QPushButton {
                        background-color: #1a5da8; color: white; border: none;
                        border-radius: 3px; padding: 6px 12px; font-weight: bold;
                    }
                    QPushButton:hover { background-color: #154a8a; }
                    QPushButton:pressed { background-color: #0f3860; }
                """)
        else:
            if dot:
                dot.setStyleSheet(
                    "color: #d32f2f; background-color: transparent; border: none;"
                )
            if text:
                text.setText("Not Connected")
                text.setStyleSheet(
                    "color: #d32f2f; background-color: transparent; border: none;"
                )
            if run_btn:
                run_btn.setEnabled(False)
                run_btn.setStyleSheet("""
                    QPushButton {
                        background-color: #b0b0b0; color: #f0f0f0; border: none;
                        border-radius: 3px; padding: 6px 12px; font-weight: bold;
                    }
                """)
        self._refresh_header_badge()

    def _log_device_transition_timing(self, ui_name: str, stage: str):
        monitor = getattr(self, "_monitor", None)
        started = getattr(monitor, "_last_transition_at", {}).get(ui_name)
        elapsed = (
            (_time.perf_counter() - started) * 1000.0
            if isinstance(started, (int, float)) else 0.0
        )
        log_name = {
            "PSU (Power Supply)": "PSU", "Audio Analyzer": "APx",
            "Microcontroller": "ISTJ", "DMM (Digital Multimeter)": "DMM",
            "Oscilloscope": "Oscilloscope",
        }.get(ui_name, ui_name)
        print(f"[DEVICE LATENCY] device={log_name} stage={stage} total_ms={elapsed:.1f}", flush=True)

    def on_device_reconnected(self, ui_name: str):
        """
        Called when DeviceMonitor detects a previously disconnected device is back.
        Updates the card dot to green and re-enables Run Self Test.
        """
        self._log_device_transition_timing(ui_name, "ui_callback_received")
        if self._equipment_test_active:
            self._defer_device_status_update(ui_name, True, "monitor reconnect")
            self._disconnect_popup_shown.discard(ui_name)
            return
        if self._is_stale_device_status_callback(ui_name, True):
            return
        self.device_status[ui_name] = True
        self._disconnect_popup_shown.discard(ui_name)
        dot = self.findChild(QLabel, f"status_dot_{ui_name}")
        txt = self.findChild(QLabel, f"status_text_{ui_name}")
        if ui_name == "Audio Analyzer":
            if dot:
                dot.setStyleSheet("color: #4caf50; background-color: transparent; border: none;")
            if txt:
                txt.setText("Connected")
                txt.setStyleSheet("color: #2e7d32; background-color: transparent; border: none;")
        else:
            if dot:
                dot.setStyleSheet("color: #4caf50; background-color: transparent; border: none;")
            if txt:
                txt.setText("Connected")
                txt.setStyleSheet("color: #2e7d32; background-color: transparent; border: none;")
        run_btn = self.findChild(QPushButton, f"run_btn_{ui_name}")
        if run_btn:
            run_btn.setEnabled(True)
            run_btn.setStyleSheet("""
                QPushButton {
                    background-color: #1a5da8;
                    color: white;
                    border: none;
                    border-radius: 3px;
                    padding: 6px 12px;
                    font-weight: bold;
                }
                QPushButton:hover { background-color: #154a8a; }
                QPushButton:pressed { background-color: #0f3860; }
            """)
        self._refresh_header_badge()
        self._log_device_transition_timing(ui_name, "card_updated")
        display_name = self._RECONNECT_DISPLAY_NAMES.get(ui_name, ui_name)
        toast_title = (
            "APx Successfully Reconnected"
            if ui_name == "Audio Analyzer"
            else f"{display_name} Reconnected"
        )
        toast = DisconnectToast(
            toast_title,
            "The device is online and ready.",
            parent=self,
            severity="info",
        )
        toast.show()
        self._log_device_transition_timing(ui_name, "toast_shown")
    def on_run_device_self_test(self, device_name: str, test_result_label: QLabel = None, last_test_key: str = None):
        # Block double-clicks / a second test while one is already open.
        if self._equipment_test_active or self._active_self_test_dialogs:
            return
        generation = self._begin_equipment_test_lifecycle()
        if generation is None:
            return
        try:
            dialog = SelfTestDialog(device_name, self, display_name=last_test_key)
        except Exception:
            self._cancel_equipment_test_start(generation)
            raise
        self._track_self_test_dialog(dialog)
        def _on_finished(result):
            if result:
                now_str = datetime.now().strftime("%d-%m-%Y %H:%M")
                lt_key = last_test_key or device_name
                self.last_test_times[lt_key] = now_str
                self.db.upsert_last_test(lt_key, now_str)
                if test_result_label:
                    test_result_label.setText(f"🕐  Last Test: {now_str}")
                    if dialog.test_result == "PASS":
                        test_result_label.setStyleSheet("""
                            QLabel {
                                color: #2e7d32;
                                background-color: #e8f5e9;
                                border: 1px solid #81c784;
                                border-radius: 4px;
                                padding: 4px 10px;
                            }
                        """)
                    else:
                        test_result_label.setStyleSheet("""
                            QLabel {
                                color: #c62828;
                                background-color: #ffebee;
                                border: 1px solid #ef9a9a;
                                border-radius: 4px;
                                padding: 4px 10px;
                            }
                        """)
            if dialog in self._active_self_test_dialogs:
                self._active_self_test_dialogs.remove(dialog)
        dialog.finished.connect(_on_finished)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
    def eventFilter(self, obj, event):
        if event.type() == event.MouseButtonPress:
            # If click is on Due button or Reset button → DO NOTHING
            if isinstance(obj, QPushButton) and obj.text() in (
                "Reset Calibration",
            ):
                return False
            # Otherwise hide all reset buttons
            for btn in self.findChildren(QPushButton, "Reset Calibration"):
                btn.setVisible(False)
        return super().eventFilter(obj, event)
    def on_view_device_logs(self, device_name: str):
        """Handle view logs for individual device (placeholder)"""
        msg = f"Viewing logs for {device_name}..."
        self.logger.log(msg, False)
        
        # Placeholder: Show logs dialog
        QMessageBox.information(
            self,
            f"Logs - {device_name}",
            f"Device logs for {device_name}:\n\n[Log entries would appear here]\n\n(Placeholder functionality)",
            QMessageBox.Ok
        )
    def on_run_all_self_tests(self):
        # Block double-clicks / a second test while one is already open.
        if self._equipment_test_active or self._active_self_test_dialogs:
            return
        generation = self._begin_equipment_test_lifecycle()
        if generation is None:
            return
        key_to_display = {
            "PSU (Power Supply)":       "PSU (POWER SUPPLY)",
            "Audio Analyzer":           "AUDIO ANALYSER",
            "Microcontroller":          "ISTJ CONTROLLER",
            "DMM (Digital Multimeter)": "DMM (DIGITAL MULTIMETER)",
            "Oscilloscope":             "OSCILLOSCOPE",
        }
        connected_keys = [k for k in key_to_display if self.device_status.get(k, False)]
        skipped_keys   = [k for k in key_to_display if not self.device_status.get(k, False)]
        try:
            dialog = SelfTestDialog(
                "All Devices", self,
                all_devices=True,
                connected_devices=connected_keys,
                skipped_devices=skipped_keys,
            )
        except Exception:
            self._cancel_equipment_test_start(generation)
            raise
        self._track_self_test_dialog(dialog)
        def _on_finished(result):
            if result:
                now_str = datetime.now().strftime("%d-%m-%Y %H:%M")
                for key in connected_keys:
                    display = key_to_display[key]
                    self.last_test_times[display] = now_str
                    self.db.upsert_last_test(display, now_str)
                    lbl = self.findChild(QLabel, f"test_result_{key}")
                    if lbl:
                        lbl.setText(f"🕐  Last Test: {now_str}")
                        if dialog.test_result == "PASS":
                            lbl.setStyleSheet("""
                                QLabel {
                                    color: #2e7d32;
                                    background-color: #e8f5e9;
                                    border: 1px solid #81c784;
                                    border-radius: 4px;
                                    padding: 4px 10px;
                                }
                            """)
                        else:
                            lbl.setStyleSheet("""
                                QLabel {
                                    color: #c62828;
                                    background-color: #ffebee;
                                    border: 1px solid #ef9a9a;
                                    border-radius: 4px;
                                    padding: 4px 10px;
                                }
                            """)
            if dialog in self._active_self_test_dialogs:
                self._active_self_test_dialogs.remove(dialog)
        dialog.finished.connect(_on_finished)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
    def on_generate_report(self):
        """Handle generate self-check report (placeholder)"""
        self.logger.log("Generating equipment self-check report...", False)
        
        QMessageBox.information(
            self,
            "Report Generated",
            "Equipment self-check report successfully generated.\n\n(Placeholder functionality - wire to report generation logic later)",
            QMessageBox.Ok
        )
    def _has_running_self_test(self) -> bool:
        """True if any tracked SelfTestDialog's worker is still running and
        hasn't already been told to abort. Used to gate navigation away
        from this screen — without this check, clicking Back or closing
        the window silently aborts a running test via
        _perform_leave_cleanup() -> _begin_cooperative_abort(), with no
        confirmation, because that path bypasses SelfTestDialog's own
        closeEvent() confirm prompt entirely."""
        for dlg in list(getattr(self, "_active_self_test_dialogs", [])):
            try:
                worker = getattr(dlg, "_worker", None)
                if worker is not None and worker.isRunning() and not getattr(dlg, "_abort_requested", False):
                    return True
            except RuntimeError:
                pass   # dialog already destroyed
        return False
    def _perform_leave_cleanup(self, selection_screen=None):
        """Start leave cleanup asynchronously; never wait on the GUI thread."""
        if self._nav_cleanup_done or self._leave_cleanup_thread is not None:
            return
        self._nav_cleanup_done = True
        self._nav_stage("Leave cleanup requested")
        app = QApplication.instance()
        refresh_thread = getattr(app, "_self_test_refresh_thread", None) if app is not None else None
        monitor = getattr(self, "_monitor", None)
        dialogs = list(getattr(self, "_active_self_test_dialogs", []))
        # Timer shutdown is marshalled to its Qt owner by the cleanup worker;
        # do not touch the monitor timer from this screen's navigation path.
        if refresh_thread is not None:
            refresh_thread.cancel()
            self._nav_stage("Refresh worker cancellation requested")
        for dialog in dialogs:
            worker = getattr(dialog, "_worker", None)
            if worker is not None and worker.isRunning() and not getattr(dialog, "_abort_requested", False):
                dialog._abort_cleanup_event = Event()
                dialog._begin_cooperative_abort()
                dialog.hide()
        self._leave_selection_screen = selection_screen
        monitor_owner = getattr(monitor, "_worker", None) if monitor is not None else None
        psu_handle = getattr(monitor_owner, "psu_inst", None)
        psu_lock = getattr(monitor, "_psu_lock", None) if monitor is not None else None
        if psu_lock is None:
            psu_lock = getattr(monitor_owner, "psu_lock", None)
        if psu_handle is None:
            for dialog in dialogs:
                worker = getattr(dialog, "_worker", None)
                automation = getattr(worker, "psu", None)
                psu_handle = getattr(automation, "psu_inst", None)
                if psu_handle is not None:
                    psu_lock = psu_lock or getattr(automation, "psu_lock", None)
                    break
        thread = _EquipmentLeaveCleanupThread(
            refresh_thread, monitor, dialogs,
            self._nav_started_at or _time.perf_counter(), parent=self,
            psu_owner=monitor_owner, psu_lock=psu_lock, psu_handle=psu_handle,
        )
        self._leave_cleanup_thread = thread
        track_worker(thread, label="EquipmentLeaveCleanup", screen=self,
                     registry=getattr(monitor, "registry", None))
        thread.completed.connect(self._on_leave_cleanup_completed)
        thread.start()
    def _nav_stage(self, name):
        started = self._nav_started_at or _time.perf_counter()
        print(f"[NAV] {name}; elapsed_ms={(_time.perf_counter()-started)*1000:.1f}")
    def _on_leave_cleanup_completed(self, success, diagnostic, thread):
        if thread is not None and thread is not self._leave_cleanup_thread:
            return
        self._leave_cleanup_thread = None
        selection = self._leave_selection_screen
        if success:
            if selection is not None:
                selection.set_hardware_coordination_locked(False)
            self._nav_stage("Navigation fully ready")
            self._nav_cleanup_done = False
            self._leave_cleanup_retry_attempt = 0
            self._leave_cleanup_failure_notified = False
            return
        message = f"Equipment Self Test cleanup did not complete: {diagnostic}"
        self.logger.log(message, True)
        print(f"[NAV] {message}")
        if selection is not None:
            self._nav_cleanup_done = False
            if not getattr(self, "_leave_cleanup_failure_notified", False):
                QMessageBox.warning(
                    selection, "Hardware Cleanup Incomplete",
                    f"{message}\n\nHardware actions remain disabled while cleanup retries automatically.",
                )
                self._leave_cleanup_failure_notified = True
            attempt = getattr(self, "_leave_cleanup_retry_attempt", 0) + 1
            self._leave_cleanup_retry_attempt = attempt
            delay_ms = min(30000, 1000 * (2 ** min(attempt - 1, 5)))
            QTimer.singleShot(delay_ms, self._retry_leave_cleanup_automatically)
    def _retry_leave_cleanup_automatically(self):
        """Retry failed listener/worker quiescence without adding a UI action."""
        if self._leave_cleanup_thread is not None or self._nav_cleanup_done:
            return
        selection = self._leave_selection_screen
        try:
            self._perform_leave_cleanup(selection_screen=selection)
        except Exception as exc:
            print(f"[NAV] Automatic equipment cleanup retry failed to start: {type(exc).__name__}: {exc}")
            self._nav_cleanup_done = False
            self._on_leave_cleanup_completed(
                False, f"Retry could not start: {type(exc).__name__}: {exc}", None,
            )
    def on_back_clicked(self):
        print("[NAV] Equipment Back clicked")
        self._nav_started_at = _time.perf_counter()
        if self._has_running_self_test():
            reply = QMessageBox.question(
                self, "Self Test Running",
                "A self test is currently running.\n\n"
                "Going back will abort it. Are you sure you want to continue?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            if reply != QMessageBox.Yes:
                return False
        self.logger.log("Returning to Test Selection from Equipment Self Check", False)
        if self._leave_requested:
            return False
        self._leave_requested = True
        self.return_to_test_selection.emit()
        return True
    def closeEvent(self, event):
        app = QApplication.instance()
        if (getattr(app, "_application_exit_requested", False)
                and getattr(self, "_safe_to_close", False)):
            event.accept()
            return
        if self._has_running_self_test():
            reply = QMessageBox.question(
                self, "Self Test Running",
                "A self test is currently running.\n\n"
                "Closing this window will abort it. Are you sure you want to continue?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            if reply != QMessageBox.Yes:
                event.ignore()
                return
        # Navigation is owned by the explicit Back button. A close event can
        # also be part of application shutdown, so it must never reuse the Back
        # signal to show Test Selection.
        event.ignore()
    def set_istj_searching(self, ui_name: str = "Microcontroller"):
        """
        Transient state while _SelfTestRefreshThread checks CH3 and
        resolves the ISTJ COM port (Req #15). Deliberately does NOT touch
        self.device_status and does NOT go through on_device_disconnected
        — this is not a connected→disconnected transition, so it must not
        arm _disconnect_popup_shown or fire the DisconnectToast. The real
        outcome still arrives via on_device_reconnected/on_device_disconnected
        exactly as before; this only paints the intermediate state so the
        card doesn't sit on stale "Connected"/"Not Connected" for the
        duration of the background scan.
        """
        if self._equipment_test_active:
            print(
                f"[DEVICE RECOVERY] device={ui_name} status=searching; "
                "UI status deferred until test closes", flush=True,
            )
            return
        dot = self.findChild(QLabel, f"status_dot_{ui_name}")
        txt = self.findChild(QLabel, f"status_text_{ui_name}")
        if dot:
            dot.setStyleSheet("color: #f9a825; background-color: transparent; border: none;")
        if txt:
            txt.setText("Searching for ISTJ Controller...")
            txt.setStyleSheet("color: #f9a825; background-color: transparent; border: none;")
    def on_device_disconnected(self, ui_name: str, message: str):
        self._log_device_transition_timing(ui_name, "ui_callback_received")
        if self._equipment_test_active:
            self._defer_device_status_update(ui_name, False, "monitor disconnect")
            self._disconnect_popup_shown.add(ui_name)
            return
        if self._is_stale_device_status_callback(ui_name, False):
            return
        self.device_status[ui_name] = False
        dot = self.findChild(QLabel, f"status_dot_{ui_name}")
        txt = self.findChild(QLabel, f"status_text_{ui_name}")
        if dot:
            dot.setStyleSheet("color: #d32f2f; background-color: transparent; border: none;")
        if txt:
            txt.setText("Not Connected")
            txt.setStyleSheet("color: #d32f2f; background-color: transparent; border: none;")
        # ── Update header status badge ────────────────────────────────────
        self._refresh_header_badge()
        self._log_device_transition_timing(ui_name, "card_updated")
        
        run_btn = self.findChild(QPushButton, f"run_btn_{ui_name}")
        if run_btn:
            run_btn.setEnabled(False)
            run_btn.setStyleSheet("""
                QPushButton {
                    background-color: #b0b0b0;
                    color: #f0f0f0;
                    border: none;
                    border-radius: 3px;
                    padding: 6px 12px;
                    font-weight: bold;
                }
            """)
            
        # ── Show popup ONCE per device per session ───────────────────────
        if ui_name in self._disconnect_popup_shown:
            return
        self._disconnect_popup_shown.add(ui_name)
        display_name = self._RECONNECT_DISPLAY_NAMES.get(ui_name, ui_name)
        toast = DisconnectToast(
            f"{display_name} Disconnected",
            "Please reconnect the device.",
            parent=self
        )
        toast.show()    
        self._log_device_transition_timing(ui_name, "toast_shown")
        
class LockedDateEdit(QDateEdit):
    def mousePressEvent(self, event):
        super().mousePressEvent(event)   # allow cursor & typing
    def focusInEvent(self, event):
        super().focusInEvent(event)      # allow keyboard focus
class CalibrationDialog(QDialog):
    def __init__(self, device_name: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Calibrate – {device_name}")
        from core.screen_utils import responsive_size
        self.setMinimumSize(400, 440)
        self.resize(responsive_size(0.28, 0.55, min_w=420, min_h=460, max_w=560, max_h=620))
        self.setStyleSheet("""
            QDialog {
                background-color: #f0f4ff;
                border: none;
            }
            QLabel {
                background: transparent;
                border: none;
            }
            QFrame {
                border: none;
                background: transparent;
            }
            QDateEdit {
                background-color: #ffffff;
                border: 1px solid #d0d8f0;
                border-radius: 8px;
                padding: 8px 14px;
                font-size: 14px;
                color: #1a1a2e;
            }
            QDateEdit::up-button,
            QDateEdit::down-button {
                width: 0px; height: 0px; border: none;
            }
            QDateEdit::up-arrow,
            QDateEdit::down-arrow {
                image: none;
            }
        """)
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(24, 20, 24, 20)
        main_layout.setSpacing(10)
        # ===== Header =====
        title = QLabel(f"Calibrate – {device_name}")
        title.setFont(QFont("Arial", 16, QFont.Bold))
        title.setAlignment(Qt.AlignCenter)
        title.setStyleSheet("color:#1a1a2e; border:none; padding-bottom: 4px;")
        main_layout.addWidget(title)
        # Blue underline accent
        accent_line = QFrame()
        accent_line.setFixedHeight(3)
        accent_line.setFixedWidth(60)
        accent_line.setStyleSheet("background-color: #1976d2; border-radius: 2px;")
        accent_wrapper = QHBoxLayout()
        accent_wrapper.addStretch()
        accent_wrapper.addWidget(accent_line)
        accent_wrapper.addStretch()
        main_layout.addLayout(accent_wrapper)
        main_layout.addSpacing(6)
        # ===== Last Calibrated Date label =====
        cal_header = QHBoxLayout()
        cal_header.setSpacing(8)
        cal_name = QLabel("Last Calibrated Date")
        cal_name.setFont(QFont("Arial", 10, QFont.Bold))
        cal_name.setStyleSheet("color:#1a1a2e; border:none;")
        cal_header.addStretch()
        cal_header.addWidget(cal_name)
        cal_header.addStretch()
        main_layout.addLayout(cal_header)
        date_row = QHBoxLayout()
        date_row.setSpacing(10)
        self.last_date = LockedDateEdit()
        self.last_date.setCalendarPopup(False)
        self.last_date.setReadOnly(False)
        self.last_date.setDisplayFormat("dd-MM-yyyy")
        self.last_date.setMinimumHeight(38)
        self.last_date.setCursor(Qt.PointingHandCursor)
        if parent and device_name in parent.calibration_data:
            last = parent.calibration_data[device_name]["last"]
            self.last_date.setDate(QDate(last.year, last.month, last.day))
        else:
            self.last_date.setDate(QDate.currentDate())
        self.last_date.dateChanged.connect(self._update_due_display)
        self.last_date.setStyleSheet("""
            QDateEdit {
                background-color: #ffffff;
                border: 1px solid #c8d4f0;
                border-radius: 10px;
                padding: 10px 16px;
                font-size: 15px;
                color: #1a1a2e;
            }
            QDateEdit:hover {
                border-color: #1976d2;
            }
        """)
        # ===== Manual Calendar Widget =====
        self.calendar = QCalendarWidget(None)
        self.calendar.setWindowFlags(Qt.Popup)
        self.calendar.setGridVisible(True)
        self.calendar.setStyleSheet("""
            QCalendarWidget {
                background-color: #f5faff;
                color: #0d47a1;
                border: 1px solid #90caf9;
                border-radius: 8px;
            }
            QCalendarWidget QToolButton {
                background: #e3f2fd; color: #0d47a1;
                border: none; border-radius: 4px;
                padding: 6px; margin: 2px;
            }
            QCalendarWidget QToolButton:hover { background: #bbdefb; }
            QCalendarWidget QAbstractItemView {
                background-color: white;
                selection-background-color: #1976d2;
                selection-color: white;
                color: #0d47a1;
                gridline-color: #bbdefb;
            }
        """)
        self.calendar.clicked.connect(self._on_date_selected)
        self.calendar.hide()
        # Inline calendar icon button (inside date field area, right side)
        inline_cal_btn = QPushButton("")
        inline_cal_btn.setCursor(Qt.PointingHandCursor)
        inline_cal_btn.setFixedSize(38, 38)
        calendar_icon_path = RESOURCES_DIR / "calendar.png"
        if calendar_icon_path.exists():
            inline_cal_btn.setIcon(QIcon(str(calendar_icon_path)))
            inline_cal_btn.setIconSize(QSize(20, 20))
        else:
            inline_cal_btn.setText("📅")  # fallback if icon missing
        inline_cal_btn.setStyleSheet("""
            QPushButton {
                background-color: #ffffff;
                border: 1px solid #c8d4f0;
                border-radius: 8px;
                font-size: 14px;
            }
            QPushButton:hover { background-color: #e8f0fe; }
        """)
        inline_cal_btn.clicked.connect(self._open_calendar)
        # Today button — outlined style matching reference
        today_btn = QPushButton("Today")
        today_btn.setCursor(Qt.PointingHandCursor)
        today_btn.setFixedHeight(38)
        today_btn.setMinimumWidth(70)
        today_btn.setFont(QFont("Arial", 9, QFont.Bold))
        today_btn.setStyleSheet("""
            QPushButton {
                background-color: #ffffff;
                border: 2px solid #1976d2;
                border-radius: 10px;
                color: #1976d2;
                padding: 0px 14px;
            }
            QPushButton:hover {
                background-color: #e8f0fe;
            }
        """)
        today_btn.clicked.connect(lambda: self.last_date.setDate(QDate.currentDate()))
        date_row.addWidget(self.last_date, 1)
        date_row.addWidget(today_btn)
        date_row.addWidget(inline_cal_btn)
        main_layout.addLayout(date_row)
        # Small hint text below date field
        hint_lbl = QLabel("Set the date the device was last calibrated.")
        hint_lbl.setAlignment(Qt.AlignCenter)
        hint_lbl.setStyleSheet("color: #8892b0; font-size: 11px; border:none;")
        main_layout.addWidget(hint_lbl)
        main_layout.addSpacing(4)
        # Thin divider
        mid_divider = QFrame()
        mid_divider.setFrameShape(QFrame.HLine)
        mid_divider.setStyleSheet("background-color: #dde3f0; border:none;")
        mid_divider.setFixedHeight(1)
        main_layout.addWidget(mid_divider)
        main_layout.addSpacing(4)
        # ===== Auto-computed Due Date =====
        due_header = QHBoxLayout()
        due_header.setSpacing(6)
        due_name = QLabel("Calibration Due Date")
        due_name.setFont(QFont("Arial", 10, QFont.Bold))
        due_name.setStyleSheet("color:#1a1a2e; border:none;")
        due_header.addStretch()
        due_header.addWidget(due_name)
        due_header.addStretch()
        main_layout.addLayout(due_header)
        due_box = QFrame()
        due_box.setStyleSheet("""
            QFrame {
                background-color: #f0faf0;
                border: 1.5px solid #66bb6a;
                border-radius: 12px;
            }
        """)
        due_box.setMinimumHeight(50)
        due_box_layout = QHBoxLayout(due_box)
        due_box_layout.setContentsMargins(16, 8, 16, 8)
        due_box_layout.setSpacing(10)
        self.due_display = QLabel()
        self.due_display.setFont(QFont("Arial", 16, QFont.Bold))
        self.due_display.setAlignment(Qt.AlignCenter)
        self.due_display.setStyleSheet("color: #2e7d32; border:none; background:transparent;")
        due_box_layout.addWidget(self.due_display, 1)
        main_layout.addWidget(due_box)
        self._update_due_display()
        # Subtext below due date box
        due_hint = QLabel("Calibration Due Date is automatically set to 1 year later.")
        due_hint.setAlignment(Qt.AlignCenter)
        due_hint.setStyleSheet("color: #8892b0; font-size: 11px; border:none;")
        main_layout.addWidget(due_hint)
        # ===== Info Box =====
        info_frame = QFrame()
        info_frame.setStyleSheet("""
            QFrame {
                background-color: #eef2ff;
                border: 1px solid #c7d2fe;
                border-radius: 10px;
            }
        """)
        info_layout = QHBoxLayout(info_frame)
        info_layout.setContentsMargins(16, 14, 16, 14)
        info_layout.setSpacing(14)
        info_icon_lbl = QLabel("i")
        info_icon_lbl.setFixedSize(32, 32)
        info_icon_lbl.setAlignment(Qt.AlignCenter)
        info_icon_lbl.setFont(QFont("Arial", 13, QFont.Bold))
        info_icon_lbl.setStyleSheet("""
            QLabel {
                background-color: #1976d2;
                color: white;
                border-radius: 16px;
                border: none;
            }
        """)
        info_layout.addWidget(info_icon_lbl, 0, Qt.AlignTop)
        info_text = QLabel(
            "The Calibration Due Date will update automatically\n"
            "when you change the Last Calibrated Date."
        )
        info_text.setWordWrap(True)
        info_text.setAlignment(Qt.AlignCenter)
        info_text.setStyleSheet("color: #374151; font-size: 11px; border:none; background:transparent;")
        info_layout.addWidget(info_text, 1)
        main_layout.addWidget(info_frame)
        main_layout.addStretch()
        # ===== Buttons =====
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(12)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setMinimumHeight(40)
        cancel_btn.setFont(QFont("Arial", 10, QFont.Bold))
        cancel_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        cancel_btn.setStyleSheet("""
            QPushButton {
                background-color: #ffffff;
                color: #374151;
                border: 1.5px solid #d1d5db;
                border-radius: 10px;
                padding: 10px 20px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #f3f4f6;
            }
        """)
        cancel_btn.clicked.connect(self.reject)
        btn_layout.addWidget(cancel_btn)
        save_btn = QPushButton("Save Calibration")
        save_btn.setMinimumHeight(40)
        save_btn.setFont(QFont("Arial", 10, QFont.Bold))
        save_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        save_btn.setStyleSheet("""
            QPushButton {
                background-color: #1976d2;
                color: white;
                border: none;
                border-radius: 10px;
                padding: 10px 20px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #1565c0;
            }
        """)
        save_btn.clicked.connect(self.accept)
        btn_layout.addWidget(save_btn)
        main_layout.addLayout(btn_layout)
        
    def _open_calendar(self):
        pos = self.last_date.mapToGlobal(
            self.last_date.rect().bottomLeft()
        )
        self.calendar.move(pos)
        self.calendar.show()
        
        
    def _update_due_display(self):
        qdate = self.last_date.date()
        last = date(qdate.year(), qdate.month(), qdate.day())
        due = _add_one_year(last)
        if hasattr(self, "due_display"):
            self.due_display.setText(due.strftime("%d-%m-%Y"))
    def _on_date_selected(self, qdate):
        self.last_date.setDate(qdate)   # ← was self.due_date
        self.calendar.hide()
class _LogSavedPopup(QDialog):
    """Minimal modern confirmation after Save Log as PDF."""
    def __init__(self, filename: str, parent=None):
        super().__init__(parent)
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFixedSize(380, 200)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        card = QFrame()
        card.setStyleSheet("""
            QFrame {
                background-color: #ffffff;
                border-radius: 12px;
                border: 1px solid #e0e0e0;
            }
        """)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(28, 24, 28, 20)
        card_layout.setSpacing(10)
        # ── Green tick circle ──────────────────────────────────────────
        tick = QLabel("✓  Saved")
        tick.setAlignment(Qt.AlignCenter)
        tick.setFixedSize(110, 48)
        tick.setFont(QFont("Arial", 14, QFont.Bold))
        tick.setStyleSheet("""
            QLabel {
                background-color: #e8f5e9;
                color: #2e7d32;
                border-radius: 24px;
                border: none;
                padding: 0px 12px;
            }
        """)
        tick_row = QHBoxLayout()
        tick_row.addStretch()
        tick_row.addWidget(tick)
        tick_row.addStretch()
        card_layout.addLayout(tick_row)
        # ── Title ──────────────────────────────────────────────────────
        title = QLabel("Log PDF Saved")
        title.setAlignment(Qt.AlignCenter)
        title.setFont(QFont("Arial", 12, QFont.Bold))
        title.setStyleSheet("color:#1a1a1a; background:transparent; border:none;")
        card_layout.addWidget(title)
        # ── Filename pill ──────────────────────────────────────────────
        name_lbl = QLabel(filename)
        name_lbl.setAlignment(Qt.AlignCenter)
        name_lbl.setWordWrap(True)
        name_lbl.setFont(QFont("Consolas", 8))
        name_lbl.setStyleSheet("""
            QLabel {
                background-color: #f5f5f5;
                color: #1a5da8;
                border: 1px solid #e0e0e0;
                border-radius: 6px;
                padding: 6px 10px;
            }
        """)
        card_layout.addWidget(name_lbl)
        card_layout.addSpacing(4)
        # ── OK button ─────────────────────────────────────────────────
        ok_btn = QPushButton("OK")
        ok_btn.setMinimumHeight(36)
        ok_btn.setFont(QFont("Arial", 10, QFont.Bold))
        ok_btn.setStyleSheet("""
            QPushButton {
                background-color: #1976d2;
                color: white;
                border: none;
                border-radius: 6px;
                padding: 8px 24px;
            }
            QPushButton:hover { background-color: #1565c0; }
            QPushButton:pressed { background-color: #0d47a1; }
        """)
        ok_btn.clicked.connect(self.accept)
        ok_row = QHBoxLayout()
        ok_row.addStretch()
        ok_row.addWidget(ok_btn)
        ok_row.addStretch()
        card_layout.addLayout(ok_row)
        outer.addWidget(card)
class _TestResultPopup(QDialog):
    """Shown automatically once a self-test finishes — actual PASS/FAIL, OK only."""
    def __init__(self, result: str, parent=None):
        super().__init__(parent)
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFixedSize(380, 240)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        card = QFrame()
        card.setStyleSheet("""
            QFrame {
                background-color: #ffffff;
                border-radius: 12px;
                border: 1px solid #e0e0e0;
            }
        """)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(28, 24, 28, 20)
        card_layout.setSpacing(10)
        is_pass = (result or "PASS").strip().upper() == "PASS"
        tick = QLabel("✓  PASS" if is_pass else "✗  FAIL")
        tick.setAlignment(Qt.AlignCenter)
        tick.setFixedSize(110, 48)
        tick.setFont(QFont("Arial", 14, QFont.Bold))
        tick.setStyleSheet("""
            QLabel {
                background-color: %s;
                color: %s;
                border-radius: 24px;
                border: none;
                padding: 0px 12px;
            }
        """ % (("#e8f5e9", "#2e7d32") if is_pass else ("#ffebee", "#c62828")))
        tick_row = QHBoxLayout()
        tick_row.addStretch()
        tick_row.addWidget(tick)
        tick_row.addStretch()
        card_layout.addLayout(tick_row)
        title = QLabel("Test Completed")
        title.setAlignment(Qt.AlignCenter)
        title.setFont(QFont("Arial", 12, QFont.Bold))
        title.setStyleSheet("color:#1a1a1a; background:transparent; border:none;")
        card_layout.addWidget(title)
        subtitle_text = (
            "Test completed successfully! Please check View Reports to view the report."
            if is_pass else
            "Test completed with failures. Please check View Reports to view the report."
        )
        subtitle = QLabel(subtitle_text)
        subtitle.setAlignment(Qt.AlignCenter)
        subtitle.setWordWrap(True)
        subtitle.setFont(QFont("Arial", 9))
        subtitle.setStyleSheet("color:#6b7280; background:transparent; border:none;")
        card_layout.addWidget(subtitle)
        card_layout.addSpacing(4)
        ok_btn = QPushButton("OK")
        ok_btn.setMinimumHeight(36)
        ok_btn.setFont(QFont("Arial", 10, QFont.Bold))
        ok_btn.setStyleSheet("""
            QPushButton {
                background-color: #1976d2;
                color: white;
                border: none;
                border-radius: 6px;
                padding: 8px 24px;
            }
            QPushButton:hover { background-color: #1565c0; }
            QPushButton:pressed { background-color: #0d47a1; }
        """)
        ok_btn.clicked.connect(self.accept)
        ok_row = QHBoxLayout()
        ok_row.addStretch()
        ok_row.addWidget(ok_btn)
        ok_row.addStretch()
        card_layout.addLayout(ok_row)
        outer.addWidget(card)
def _safe_timer_stop(timer):
    """QTimer.stop()/start() must run on the thread the timer lives in.
    Calling them directly from SelfTestWorker's QThread produces
    'Timers cannot be stopped/started from another thread' and silently
    does nothing — the reconnect timer keeps firing alongside the
    self-test's own CH3/ISTJ handling. Route through invokeMethod so the
    call actually lands on the main thread."""
    if timer is None:
        return
    QMetaObject.invokeMethod(timer, "stop", Qt.QueuedConnection)
def _safe_timer_start(timer):
    if timer is None:
        return
    QMetaObject.invokeMethod(timer, "start", Qt.QueuedConnection)
# after
class SelfTestWorker(QThread):
    LIFECYCLE_RUNNING = "running"
    LIFECYCLE_ABORT_REQUESTED = "abort_requested"
    LIFECYCLE_COMPLETION_CLEANUP = "completion_cleanup"
    LIFECYCLE_ABORT_CLEANUP = "abort_cleanup"
    LIFECYCLE_COMPLETION_READY = "completion_ready"
    LIFECYCLE_ABORT_STOPPED = "abort_stopped"
    LIFECYCLE_ABORTED = "aborted"
    LIFECYCLE_COMPLETED = "completed"
    LIFECYCLE_FAILED = "failed"
    lifecycle_signal = pyqtSignal(str, object)
    log_signal      = pyqtSignal(str, bool)
    done_signal     = pyqtSignal(bool)
    operator_signal = pyqtSignal(str, str, str)   # title, message, image_path
    operator_yesno_signal = pyqtSignal(str, str, str)
    queue_popup_signal = pyqtSignal(str, str, object, str, object, object)  # title, message, image_path, buttons, extra, callback
    clear_log_signal = pyqtSignal()   # fired right before the device's own test module starts
    psu_recovery_popup_signal = pyqtSignal(object)
    psu_recovery_abort_signal = pyqtSignal()
    def __init__(self, device_name, all_devices, connected_devices, skipped_devices, monitor=None):
        super().__init__()
        self.device_name       = device_name
        self.all_devices       = all_devices
        self.connected_devices = connected_devices
        self.skipped_devices   = skipped_devices
        self._passed           = True
        self._operator_event = Event()
        self._psu_abort_ack_event = Event()
        self._psu_abort_signal_connected = False
        self._psu_popup_signal_connected = False
        self._psu_popup_close_ack_required = False
        self._psu_recovery_cancelled = False
        self.abort_event = Event()
        # Guard Abort against a race with normal completion. Once completion
        # cleanup starts, the dialog must not launch the separate abort path.
        self._lifecycle_lock = Lock()
        self._lifecycle_state = self.LIFECYCLE_RUNNING
        self.run_generation = uuid.uuid4().hex
        # A cooperative execution gate lets the dialog pause this worker while
        # the Abort decision is open, without waiting on the GUI thread.
        self._execution_gate = Event()
        self._execution_gate.set()
        self._pause_ack_event = Event()
        self.last_operator_response = None  # "YES" / "NO",
        self.last_operator_popup_closed = False
        self._monitor          = monitor   # DeviceMonitor reference for pause/resume
        self.instrument_registry = getattr(monitor, "registry", None)
        self.psu_host = SelfTestPSUHost(self)
        self.psu = PSUAutomation(self.psu_host)
        self.osc_conn = None   # OscilloscopeConnection, borrowed from DeviceMonitor in pre-step
        self._cleanup_done = False   # guards _cleanup_after_test() idempotency
        self._dmm_handed_back = False
        self._equipment_apx_cleanup_started = False
        self._initialization_stage = None
        self._board_prompt_shown = False   # "ISTJ board connected" popup shown once per "All Devices" run
        # SELF-TEST ABORT SAFETY: name of the device whose test is running
        # right now, so a confirmed abort can OFF exactly that test's relays.
        self._current_device_name = None
        # ── Attributes required by STM32RelayController's relay-failure
        # escalation paths (_prompt_retry_or_abort, _prompt_psu_recovery_or_abort,
        # _prompt_relay_reset_retry_or_abort) once this worker is registered
        # as the active screen in run() below. Without these, a relay
        # failure during a self test either crashes those paths (nothing
        # to call screen._psu_ready_event on) or, with no screen
        # registered at all, silently aborts with no popup shown.
        self._relay_error_active = False
        self._skip_relay_reset_on_abort = False
        self._relay_ready_event = Event()
        self._relay_ready_event.set()
        self._relay_recovery_lock = __import__("threading").Lock()
        self._relay_recovery_snapshot_required = False
        self._relay_recovery_pending_current_command = False
        self._relay_recovery_resume_pending = False
        self._pending_ch1_restore_after_relay = False
        self._pending_ch1_intent_version = None
        self._psu_ready_event = Event()
        self._psu_ready_event.set()   # self tests have no PSU-pause semantics — stay "ready"
        self._prev_active_screen = None   # saved/restored around run()
        self._relay_hooks_installed = False
        print("[THREAD] SelfTestWorker CREATED")

    def lifecycle_state(self):
        lock = getattr(self, "_lifecycle_lock", None)
        if lock is None:
            return getattr(self, "_lifecycle_state", self.LIFECYCLE_RUNNING)
        with lock:
            return self._lifecycle_state

    def _record_initialization_stage(self, stage: str, phase: str, **details):
        """Record coarse startup boundaries with the current authoritative sessions."""
        self._initialization_stage = stage
        try:
            from core.crash_diagnostics import event as _crash_event
            _crash_event(
                "EQUIPMENT_SELF_TEST_INITIALIZATION_STAGE", screen=self,
                mode=("Equipment Self Test / All Devices" if self.all_devices
                      else f"Equipment Self Test / {self.device_name}"),
                registry=self.instrument_registry, owner=self.psu,
                stage=stage, phase=phase,
                current_device=getattr(self, "_current_device_name", None),
                **details,
            )
        except Exception:
            # Diagnostic failure must never change test execution.
            pass

    def request_abort(self):
        """Atomically claim Abort only while test operations are active."""
        lock = getattr(self, "_lifecycle_lock", None)
        if lock is None:
            lock = Lock()
            self._lifecycle_lock = lock
            self._lifecycle_state = getattr(self, "_lifecycle_state", self.LIFECYCLE_RUNNING)
        with lock:
            if self._lifecycle_state != self.LIFECYCLE_RUNNING:
                return False
            self._lifecycle_state = self.LIFECYCLE_ABORT_REQUESTED
            self.abort_event.set()
            state = self._lifecycle_state
        self.lifecycle_signal.emit(state, self.run_generation)
        return True

    def _begin_completion_cleanup(self):
        lock = getattr(self, "_lifecycle_lock", None)
        if lock is None:
            self._lifecycle_lock = Lock()
            lock = self._lifecycle_lock
            self._lifecycle_state = getattr(self, "_lifecycle_state", self.LIFECYCLE_RUNNING)
        with lock:
            if self._lifecycle_state == self.LIFECYCLE_RUNNING:
                self._lifecycle_state = self.LIFECYCLE_COMPLETION_CLEANUP
            state = self._lifecycle_state
        if state == self.LIFECYCLE_COMPLETION_CLEANUP:
            self.lifecycle_signal.emit(state, self.run_generation)
        return state

    def _begin_worker_cleanup(self):
        with self._lifecycle_lock:
            if self._lifecycle_state == self.LIFECYCLE_ABORT_REQUESTED:
                self._lifecycle_state = self.LIFECYCLE_ABORT_CLEANUP
            elif self._lifecycle_state == self.LIFECYCLE_RUNNING:
                self._lifecycle_state = self.LIFECYCLE_COMPLETION_CLEANUP
            state = self._lifecycle_state
        self.lifecycle_signal.emit(state, self.run_generation)
        return state

    def _finish_worker_cleanup(self):
        with self._lifecycle_lock:
            if self._lifecycle_state == self.LIFECYCLE_ABORT_REQUESTED:
                self._lifecycle_state = self.LIFECYCLE_ABORT_STOPPED
            elif self._lifecycle_state == self.LIFECYCLE_ABORT_CLEANUP:
                self._lifecycle_state = self.LIFECYCLE_ABORT_STOPPED
            elif self._lifecycle_state == self.LIFECYCLE_COMPLETION_CLEANUP:
                self._lifecycle_state = self.LIFECYCLE_COMPLETION_READY
            state = self._lifecycle_state
        self.lifecycle_signal.emit(state, self.run_generation)

    def mark_ui_completed(self, passed=True):
        with self._lifecycle_lock:
            if self._lifecycle_state == self.LIFECYCLE_COMPLETION_READY:
                self._lifecycle_state = (
                    self.LIFECYCLE_COMPLETED if passed else self.LIFECYCLE_FAILED
                )
            state = self._lifecycle_state
        self.lifecycle_signal.emit(state, self.run_generation)

    def mark_ui_aborted(self):
        with self._lifecycle_lock:
            if self._lifecycle_state == self.LIFECYCLE_ABORT_STOPPED:
                self._lifecycle_state = self.LIFECYCLE_ABORTED
            state = self._lifecycle_state
        self.lifecycle_signal.emit(state, self.run_generation)
    # ------------------------------------------------------------------
    # Cooperative cancellation
    # ------------------------------------------------------------------
    def is_aborted(self) -> bool:
        return self.abort_event.is_set()

    def check_abort(self):
        while not self.abort_event.is_set() and not self._execution_gate.is_set():
            self._pause_ack_event.set()
            self._execution_gate.wait(0.05)
        self._pause_ack_event.clear()
        if self.abort_event.is_set():
            raise TestAbortRequested()
    def abortable_sleep(self, seconds: float):
        """Sleep in small slices, raising TestAbortRequested the moment
        an abort is requested instead of blocking the full duration."""
        end = _time.monotonic() + seconds
        while True:
            self.check_abort()
            remaining = end - _time.monotonic()
            if remaining <= 0:
                return
            _time.sleep(min(0.1, remaining))
    def confirm_board_connected(self):
        """
        Shows the 'ISTJ Self test board is properly connected' popup and
        blocks until the operator clicks OK. In an "All Devices" run it is
        shown only for the first device; later devices skip it. A
        single-device run always shows it.
        """
        if self.all_devices and self._board_prompt_shown:
            return
        self.operator_signal.emit(
            "⚠ Operator Action Required",
            "• Please ensure that the ISTJ Self test board is properly connected.",
            str(RESOURCES_DIR / "self_test.jpeg")
        )
        while not self._operator_event.wait(0.05):
            self.check_abort()
        self.check_abort()
        self._board_prompt_shown = True
    # AFTER
    def run(self):
        print("[THREAD] SelfTestWorker STARTED")
        # ── Claim STM32RelayController's single global "active screen"
        # slot for the duration of this self test, so any relay-command
        # failure routes its retry/abort popup to THIS worker's own dialog
        # instead of a stale Single/Full Test screen or None.
        self._prev_active_screen = STM32RelayController._active_screen
        STM32RelayController.register_screen(self)
        # Equipment test relay ACKs feed the same tracker as Full/Single Test.
        # Clear only at this run boundary so a stale prior test snapshot is
        # never restored into the current device sequence.
        from core.relay_hooks import install_relay_hooks, remove_relay_hooks
        SharedRelayStateTracker.clear()
        install_relay_hooks(self)
        self._relay_hooks_installed = True
        # ── Install the DEDICATED Equipment Self Test APx crash-recovery
        # hooks (read_apx_meter, read_apx_thd_freq, generator_control) once
        # for the WHOLE run — covers both a single-device test and "Run
        # All Self Tests" in one install/remove pair, instead of each
        # APx-using test module (self_istj.py, self_audio_analyser.py,
        # self_oscilloscope.py) installing/removing its own copy. Harmless
        # to install even for a device that never touches APx (PSU, DMM,
        # Ethernet, RS232/RS422) — the wrapped functions are simply never
        # called in that case.
        #
        # This is intentionally core.equipment_apx_recovery, NOT
        # core.apx_recovery — a separate, operator-driven "Retry" button
        # recovery specific to this screen. It does not touch and is not
        # touched by core.apx_recovery (used by the tuning/Single-Test/
        # Full-Test workflow) or by the generic relay/STM32 recovery used
        # in self_dmm.py / self_psu.py.
        from core.equipment_apx_recovery import (
            install_equipment_apx_recovery_hooks,
            remove_equipment_apx_recovery_hooks,
        )
        from devices.oscilloscope_connection import OSC_SESSION_LOCK
        # Keep monitor rediscovery and handle retirement out for the complete
        # test/handback lifetime. VISA calls still use OSC_IO_LOCK individually.
        OSC_SESSION_LOCK.acquire()
        try:
            install_equipment_apx_recovery_hooks(self)
        except Exception:
            remove_equipment_apx_recovery_hooks()
            if self._relay_hooks_installed:
                remove_relay_hooks()
                self._relay_hooks_installed = False
            SharedRelayStateTracker.clear()
            if STM32RelayController._active_screen is self:
                STM32RelayController._active_screen = self._prev_active_screen
            OSC_SESSION_LOCK.release()
            raise
        try:
            if self.all_devices:
                self.log_signal.emit("[INIT]    Initializing full system test sequence...", False)
                for name in self.skipped_devices:
                    self.log_signal.emit(
                        f"[SKIP]    ⚠ {name} – Not Connected. Self test skipped.", False
                    )
                _monitor = self._monitor
                if _monitor is not None:
                    self._record_initialization_stage("device_monitor_pause", "started")
                    if not _monitor.pause_for_self_test(self.abort_event):
                        self.check_abort()
                        raise RuntimeError("Device Monitor polling did not quiesce for Run All Self Tests")
                    invalid_sessions = set(
                        getattr(_monitor, "_last_invalid_worker_sessions", ())
                    )
                    if invalid_sessions:
                        display_names = {
                            "psu": "PSU (Power Supply)",
                            "dmm": "DMM (Digital Multimeter)",
                            "oscilloscope": "Oscilloscope",
                        }
                        unavailable = [display_names.get(key, key) for key in sorted(invalid_sessions)]
                        self._passed = False
                        self.log_signal.emit(
                            "[ERROR] Run All stopped before test execution because these VISA sessions "
                            "failed live validation: " + ", ".join(unavailable), True,
                        )
                        raise RuntimeError(
                            "Invalid instrument session(s): " + ", ".join(unavailable)
                        )
                    self._record_initialization_stage("device_monitor_pause", "completed")
                    self._record_initialization_stage("registry_session_adoption", "started")
                    self._adopt_registry_sessions()
                    self._record_initialization_stage("registry_session_adoption", "completed")
                    self.log_signal.emit("[SELF-TEST] Device listeners paused for self-test", False)
                try:
                    self._record_initialization_stage("run_all_sequence_initialization", "started")
                    self._run_all_device_tests()
                    self._record_initialization_stage("run_all_sequence_initialization", "completed")
                finally:
                    if _monitor is not None:
                        self._sync_registry_sessions()
                        self.log_signal.emit(
                            "[SELF-TEST] Device Monitor sessions retained; polling resumes after result dismissal",
                            False,
                        )
                if self.connected_devices:
                    verdict = "PASSED" if self._passed else "FAILED"
                    self.log_signal.emit(
                        f"[DONE]    {'✅' if self._passed else '❌'} "
                        f"Full system self-test {verdict} (connected devices only).", False
                    )
                else:
                    self.log_signal.emit(
                        "[DONE]    ⚠ No devices connected — nothing to test.", False
                    )
            else:
                self._run_single(self.device_name)
        except TestAbortRequested:
            print("[THREAD] SelfTestWorker ABORT REQUESTED (caught in run())")
            self._passed = False
            self.log_signal.emit("[ABORT] Self test cancelled by operator", False)
        except Exception as e:
            import traceback as _traceback
            try:
                from core.crash_diagnostics import event as _crash_event
                _crash_event(
                    "EQUIPMENT_SELF_TEST_EXCEPTION", screen=self,
                    mode=("Equipment Self Test / All Devices" if self.all_devices
                          else f"Equipment Self Test / {self.device_name}"),
                    registry=self.instrument_registry, owner=self.psu,
                    stage=self._initialization_stage,
                    exception_type=type(e).__name__, exception_message=str(e),
                    traceback=_traceback.format_exc(),
                )
            except Exception:
                pass
            self.log_signal.emit(f"[ERROR]   Unexpected error: {e}", True)
            self._passed = False
        finally:
            try:
                self._begin_worker_cleanup()
                print("[THREAD] SelfTestWorker CLEANUP START")
                self._cleanup_after_test()
            # ── Release the active-screen slot back to whatever it was
            # before this self test claimed it, so a later Single/Full
            # Test's relay-failure popups aren't misrouted here.
                if STM32RelayController._active_screen is self:
                    STM32RelayController._active_screen = self._prev_active_screen
                if self._relay_hooks_installed:
                    remove_relay_hooks()
                    self._relay_hooks_installed = False
                SharedRelayStateTracker.clear()
                remove_equipment_apx_recovery_hooks()
                self._finish_worker_cleanup()
                print("[THREAD] SelfTestWorker CLEANUP COMPLETE")
            finally:
                OSC_SESSION_LOCK.release()
        print("[THREAD] SelfTestWorker RUN RETURNING")
        self.done_signal.emit(self._passed)
        
    
    def _force_psu_ch1_ch2_off(self):
        """
        Safety net between devices in an "All Devices" run. Each device's
        own test module already turns CH1/CH2 off at its own clean end —
        but if that write ever silently doesn't land (e.g. a VISA hiccup
        during the pre-step that immediately follows), the previous
        device's voltage can carry straight into the next device's setup.
        This forces both channels off unconditionally after every device,
        so the next device always starts from a known, de-energized state.
        CH3 is deliberately excluded — it's the ISTJ board's own power,
        managed separately by the pre-step/reconnect-timer logic.
        self.psu.psu_inst can be None even though a PSU is physically
        connected and energized — e.g. this device's own pre-step failed
        to borrow/open a handle, while the PREVIOUS device (which left
        CH1/CH2 on) was using a handle borrowed straight from
        DeviceMonitor's worker. Falls back to that shared handle or uses
        the saved PSU address for targeted lifecycle recovery. This safety
        barrier never scans VISA resources and fails closed without a handle
        or saved address.
        Returns True only when both OFF states are verified. Run All stops
        before the next device if this required safety check fails.
        """
        try:
            psu_inst = getattr(self.psu, "psu_inst", None)
            psu_lock = getattr(self.psu, "psu_lock", None)
            if psu_inst is None:
                _monitor = self._monitor
                _registry = getattr(_monitor, "registry", None) if _monitor is not None else None
                _session = _registry.get("psu") if _registry is not None else None
                if _session is not None and _session.connected and _session.handle is not None:
                    self.psu.bind_session(
                        _session.handle, _session.resource_manager,
                        owner=_session.resource_manager_owner,
                        io_lock=_session.io_lock or getattr(_monitor, "_psu_lock", None),
                    )
                    psu_inst = self.psu.psu_inst
                    psu_lock = self.psu.psu_lock
                _worker = getattr(_monitor, "_worker", None) if _monitor is not None else None
                if psu_inst is None and _registry is None:
                    psu_inst = getattr(_worker, "psu_inst", None) if _worker is not None else None
                    psu_lock = getattr(_monitor, "_psu_lock", None) if _monitor is not None else None
            if psu_inst is None and not getattr(self.psu, "_psu_resource_name", None):
                self.log_signal.emit(
                    "[SAFETY] No current PSU handle or saved resource address; "
                    "cannot verify CH1/CH2 OFF before the next device.", True
                )
                return False
            # The fallback paths above can leave self.psu.psu_inst empty
            # (handle borrowed straight from DeviceMonitor's worker). Adopt
            # it so the verified forced-OFF / recapture works on it.
            if psu_inst is not None and getattr(self.psu, "psu_inst", None) is None:
                self.psu.psu_inst = psu_inst
                if psu_lock is not None:
                    self.psu.psu_lock = psu_lock
            all_channels_off = True
            for ch in (1, 2):
                try:
                    ok = self.psu.ensure_channel_off(ch)
                except Exception as exc:
                    ok = False
                    print(f"[SAFETY] PSU CH{ch} OFF verification raised: {exc}")
                if not ok:
                    print(f"[SAFETY] PSU CH{ch} OFF could not be verified")
                    all_channels_off = False
            if self.all_devices and all_channels_off:
                self._sync_registry_sessions()
            return all_channels_off
        except Exception:
            return False
    def _adopt_registry_sessions(self):
        """Bind Run All Self Tests to the sessions DeviceMonitor published."""
        registry = self.instrument_registry
        if registry is None:
            return
        sessions = registry.snapshot()
        psu_session = sessions["psu"]
        self._record_initialization_stage(
            "PSU session adoption", "started", registry_generation=psu_session.generation,
            resource=psu_session.resource_name, handle_id=(hex(id(psu_session.handle))
                                                          if psu_session.handle is not None else None),
            resource_manager_id=(hex(id(psu_session.resource_manager))
                                if psu_session.resource_manager is not None else None),
            resource_owner=psu_session.resource_manager_owner,
        )
        if psu_session.connected and psu_session.handle is not None:
            self.psu.bind_session(
                psu_session.handle,
                psu_session.resource_manager,
                owner=psu_session.resource_manager_owner,
                io_lock=psu_session.io_lock or self._monitor._psu_lock,
            )
        else:
            self.psu.bind_session(
                None, psu_session.resource_manager,
                owner=psu_session.resource_manager_owner,
                io_lock=psu_session.io_lock or self._monitor._psu_lock,
            )
        self._record_initialization_stage("PSU session adoption", "completed")
        dmm_session = sessions["dmm"]
        self._record_initialization_stage(
            "DMM session binding", "started", registry_generation=dmm_session.generation,
            resource=dmm_session.resource_name, handle_id=(hex(id(dmm_session.handle))
                                                          if dmm_session.handle is not None else None),
            resource_manager_id=(hex(id(dmm_session.resource_manager))
                                if dmm_session.resource_manager is not None else None),
            resource_owner=dmm_session.resource_manager_owner,
        )
        self._bind_dmm_registry_session()
        self._record_initialization_stage("DMM session binding", "completed")
        dmm_session = registry.get("dmm")
        if self._monitor._worker is not None:
            self._monitor._worker.dmm_connection = (
                dmm_session.handle if dmm_session.connected else None
            )
        scope_session = sessions["oscilloscope"]
        self._record_initialization_stage(
            "oscilloscope session adoption", "started",
            registry_generation=scope_session.generation,
            resource=scope_session.resource_name,
            handle_id=(hex(id(scope_session.handle)) if scope_session.handle is not None else None),
            resource_manager_id=(hex(id(scope_session.resource_manager))
                                if scope_session.resource_manager is not None else None),
            resource_owner=scope_session.resource_manager_owner,
        )
        if scope_session.connected and scope_session.handle is not None:
            conn = OscilloscopeConnection()
            conn.instrument = scope_session.handle
            conn.resource_string = scope_session.resource_name
            conn.rm = scope_session.resource_manager
            if scope_session.identity:
                conn.identification = conn._parse_idn_response(scope_session.identity)
            self.osc_conn = conn
        self._record_initialization_stage("oscilloscope session adoption", "completed")
        apx_session = sessions["audio_analyzer"]
        self._record_initialization_stage(
            "APx session adoption", "started", registry_generation=apx_session.generation,
            handle_id=(hex(id(apx_session.handle)) if apx_session.handle is not None else None),
            resource_owner=apx_session.resource_manager_owner,
        )
        if apx_session.connected and apx_session.handle is not None:
            import devices.apx_analyzer as apx_module
            if apx_module.get_apx() is not apx_session.handle:
                apx_module.set_apx(apx_session.handle)
        self._record_initialization_stage("APx session adoption", "completed")
        istj_session = sessions["istj"]
        self._record_initialization_stage(
            "ISTJ session adoption", "started", registry_generation=istj_session.generation,
            resource=istj_session.resource_name,
            handle_id=(hex(id(istj_session.handle)) if istj_session.handle is not None else None),
            resource_owner=istj_session.resource_manager_owner,
        )
        if istj_session.connected and istj_session.handle is not None:
            from core.stm32_commands import STM32RelayController
            if getattr(istj_session.handle, "is_open", False):
                STM32RelayController._default_state_conn = istj_session.handle
        self._record_initialization_stage("ISTJ session adoption", "completed")

    def _bind_dmm_registry_session(self):
        """Bind this worker to the application's authoritative DMM session."""
        registry = self.instrument_registry
        if registry is None:
            return False
        import core.dmm_reader as dmm_module
        monitor = self._monitor
        publisher = None
        listener_state = None
        if monitor is not None and getattr(monitor, "registry", None) is registry:
            publisher = getattr(monitor, "publish_run_all_dmm_session", None)
            listener_state = getattr(monitor, "dmm_listener_diagnostics", None)
        return dmm_module.bind_instrument_registry(
            registry, session_publisher=publisher,
            listener_state_provider=listener_state,
        )

    def _restore_equipment_relay_snapshot(self) -> bool:
        """Restore the shared acknowledged relay snapshot after CH3 loss."""
        self.check_abort()
        ok = SharedRelayStateTracker.restore_all(
            self, delay=0.1, readiness_confirmed=True,
        )
        self.check_abort()
        return bool(ok)

    def _equipment_psu_transaction(self, operation, *, retry_read_only=False):
        """Run PSU I/O against DeviceMonitor's authoritative owner, if present."""
        from psu.psu_transactions import run_psu_transaction
        monitor = self._monitor
        owner = getattr(monitor, "_worker", None) if monitor is not None else None
        fallback_lock = getattr(monitor, "_psu_lock", None) if monitor is not None else None
        registry = getattr(monitor, "registry", None) if monitor is not None else None
        if registry is not None:
            session = registry.get("psu")
            if (not session.connected or session.handle is None
                    or (owner is not None and session.handle is not getattr(owner, "psu_inst", None))):
                raise RuntimeError("InstrumentRegistry has no matching connected PSU session")
        if owner is None:
            fallback_lock = getattr(self.psu, "psu_lock", fallback_lock)
        try:
            return run_psu_transaction(
                owner, fallback_lock, getattr(self.psu, "psu_inst", None), operation,
                on_session=lambda inst: setattr(self.psu, "psu_inst", inst),
            )
        except Exception as exc:
            if not retry_read_only:
                raise
            stale = getattr(self.psu, "psu_inst", None)
            if not self.psu_host.recover_psu_session(stale, exc):
                raise RuntimeError("PSU read failed and shared recovery did not complete") from exc
            return run_psu_transaction(
                owner, fallback_lock, getattr(self.psu, "psu_inst", None), operation,
                on_session=lambda inst: setattr(self.psu, "psu_inst", inst),
            )

    def _inspect_equipment_psu_for_relay_recovery(self):
        """Return independent PSU health and actual output state; ISTJ errors never classify PSU."""
        def inspect(inst):
            identity = str(inst.query("*IDN?")).strip()
            if "DP832" not in identity.upper():
                raise RuntimeError(f"PSU identity is not DP832: {identity!r}")
            ch3 = str(inst.query(":OUTP? CH3")).strip().upper()
            if ch3 in ("1", "ON"):
                ch3_state = "ON"
            elif ch3 in ("0", "OFF"):
                ch3_state = "OFF"
            else:
                raise RuntimeError(f"Invalid PSU CH3 readback: {ch3!r}")
            ch1 = str(inst.query(":OUTP? CH1")).strip().upper()
            if ch1 in ("1", "ON"):
                ch1_state = "ON"
            elif ch1 in ("0", "OFF"):
                ch1_state = "OFF"
            else:
                ch1_state = "UNKNOWN"
            return ch3_state, ch1_state
        try:
            ch3, ch1 = self._equipment_psu_transaction(inspect, retry_read_only=True)
            print(f"[EQUIPMENT RECOVERY] PSU session valid; CH3 state={ch3}; CH1 state={ch1}")
            return True, ch3, ch1
        except Exception as exc:
            print(f"[EQUIPMENT RECOVERY] PSU session invalid: {type(exc).__name__}: {exc}")
            return False, None, None

    def _enable_equipment_ch3(self):
        """Rearm CH3 protection, enabling/restoring its output only if needed."""
        def restore_ch3(inst):
            state = str(inst.query(":OUTP? CH3")).strip().upper()
            if state not in ("0", "1", "OFF", "ON"):
                raise RuntimeError(f"Invalid PSU CH3 readback: {state!r}")
            is_on = state in ("1", "ON")
            if not is_on:
                inst.write("SOUR3:VOLT 5.0")
                inst.write("SOUR3:CURR 1.0")
            inst.write("SOUR3:CURR:PROT 1.2")
            inst.write("SOUR3:CURR:PROT:STAT ON")
            if is_on:
                return
            self.check_abort()
            inst.write("SOUR3:CURR:PROT:CLE")
            inst.write(":OUTP CH3,ON")
            state = str(inst.query(":OUTP? CH3")).strip().upper()
            if state not in ("1", "ON"):
                raise RuntimeError(f"PSU CH3 ON was not verified ({state!r})")
        self._equipment_psu_transaction(restore_ch3)

    def _recover_relay_failure(self, relay_name: str) -> str:
        """Full Test-style PSU/CH3 classification followed by independent ISTJ recovery."""
        if self.abort_event.is_set():
            return "abort"
        if not self._relay_recovery_lock.acquire(blocking=False):
            print("[EQUIPMENT RECOVERY] Recovery already active; refusing a competing worker")
            return "recovery_failed"
        self._relay_error_active = True
        self._relay_recovery_snapshot_required = False
        try:
            print(f"[EQUIPMENT RECOVERY] Failure detected device=ISTJ operation={relay_name}")
            psu_valid, ch3_state, ch1_state = self._inspect_equipment_psu_for_relay_recovery()
            if self.abort_event.is_set():
                return "abort"
            if not psu_valid:
                print("[EQUIPMENT RECOVERY] Selected recovery path=PSU_SESSION_INVALID")
                # Reuse DeviceMonitor's targeted DP832 discovery/publication.
                # The legacy PSUAutomation reconnect toggles CH3 and creates
                # a competing VISA session, so it is not used for this path.
                if not self.psu_host.recover_psu_session(
                        getattr(self.psu, "psu_inst", None),
                        RuntimeError("PSU validation failed during relay recovery")):
                    print("[EQUIPMENT RECOVERY] Failed at stage=shared PSU recovery")
                    return "prompt"
                if self.abort_event.is_set():
                    return "abort"
                psu_valid, ch3_state, ch1_state = self._inspect_equipment_psu_for_relay_recovery()
                if not psu_valid:
                    print("[EQUIPMENT RECOVERY] Failed at stage=PSU reconnect/validation")
                    return "prompt"
            if self.abort_event.is_set():
                return "abort"
            if ch3_state == "OFF":
                print("[EQUIPMENT RECOVERY] Selected recovery path=CH3_OFF_RESTORE")
                self._relay_recovery_snapshot_required = True
                self._pending_ch1_restore_after_relay = ch1_state == "ON"
            else:
                print("[EQUIPMENT RECOVERY] Selected recovery path=CH3_ALREADY_ON")
                self._pending_ch1_restore_after_relay = False
            # CH3 protection can be disabled after PSU recovery even when the
            # output readback is already ON, so rearm it on both recovery paths.
            self._enable_equipment_ch3()
            if self.abort_event.is_set():
                return "abort"
            status = STM32RelayController.recover_and_sync_once(
                self, abort_event=self.abort_event,
            )
            print(f"[ISTJ RECOVERY] Automatic Retry {'succeeded' if status == 'SYNC_CONFIRMED' else 'failed'} status={status}")
            if self.abort_event.is_set() or status == "ABORTED":
                return "abort"
            if status != "SYNC_CONFIRMED":
                return "prompt"
            if self._relay_recovery_snapshot_required:
                print(f"[RELAY TRACKER] Saved state count={len(SharedRelayStateTracker.snapshot())}")
                if not self._restore_equipment_relay_snapshot():
                    print("[EQUIPMENT RECOVERY] Failed at stage=saved relay restoration")
                    return "prompt"
                self._pending_ch1_intent_version = getattr(self, "_ch1_intent_version", 0)
                self._relay_recovery_pending_current_command = True
            self._relay_recovery_resume_pending = True
            return "retry"
        except TestAbortRequested:
            return "abort"
        except Exception as exc:
            print(f"[EQUIPMENT RECOVERY] Failed at stage=PSU/CH3/ISTJ recovery: {type(exc).__name__}: {exc}")
            return "prompt"
        finally:
            self._relay_error_active = False
            self._relay_recovery_lock.release()
    def _recover_istj_after_retry(self, relay_name: str) -> str:
        """Use bounded authoritative ISTJ recovery for serial-only retries."""
        self.check_abort()
        status = STM32RelayController.recover_and_sync_once(
            self, abort_event=self.abort_event,
        )
        if self.abort_event.is_set() or status == "ABORTED":
            return "abort"
        if status == "SYNC_CONFIRMED":
            if self._relay_recovery_snapshot_required:
                if not self._restore_equipment_relay_snapshot():
                    return "recovery_failed"
                self._pending_ch1_intent_version = getattr(self, "_ch1_intent_version", 0)
                self._relay_recovery_pending_current_command = True
            self._relay_recovery_resume_pending = True
            return "retry"
        return "recovery_failed"

    def _finish_recovered_relay_operation(self) -> bool:
        """Finish the interrupted relay ACK, then restore CH1 only when saved ON."""
        if self.abort_event.is_set():
            return False
        if not self._relay_recovery_pending_current_command:
            return True
        self._relay_recovery_pending_current_command = False
        self._relay_recovery_snapshot_required = False
        if not self._pending_ch1_restore_after_relay:
            print("[CH1 RECOVERY] Decision=LEAVE_OFF")
            return True
        print("[CH1 RECOVERY] Decision=RESTORE_ON")
        try:
            self.check_abort()
            def restore_ch1(inst):
                inst.write("SOUR1:VOLT 28.0")
                inst.write("SOUR1:CURR 2.6")
                inst.write("SOUR1:CURR:PROT 2.8")
                inst.write("SOUR1:CURR:PROT:STAT ON")
                self.check_abort()
                inst.write("SOUR1:CURR:PROT:CLE")
                inst.write(":OUTP CH1,ON")
                state = str(inst.query(":OUTP? CH1")).strip().upper()
                if state not in ("1", "ON"):
                    raise RuntimeError(f"PSU CH1 ON was not verified ({state!r})")
            self._equipment_psu_transaction(restore_ch1)
            self.check_abort()
            print("[CH1 RECOVERY] Readback=ON; completed")
            self._pending_ch1_restore_after_relay = False
            return True
        except Exception as exc:
            print(f"[CH1 RECOVERY] Failed: {type(exc).__name__}: {exc}")
            return False

    def _publish_psu_session(self, handle, resource_manager, owner=None):
        """Transfer a validated self-test PSU session to DeviceMonitor."""
        monitor = self._monitor
        if monitor is None:
            return owner
        publish = getattr(monitor, "publish_psu_session", None)
        if publish is not None:
            publish(handle, resource_manager, "DeviceMonitor")
        elif self.instrument_registry is not None:
            current = self.instrument_registry.get("psu")
            self.instrument_registry.publish(
                "psu", handle,
                resource_name=getattr(handle, "resource_name", None),
                identity=current.identity,
                resource_manager=resource_manager or current.resource_manager,
                resource_manager_owner="DeviceMonitor",
                io_lock=getattr(monitor, "_psu_lock", self.psu.psu_lock),
            )
        return "DeviceMonitor"
    def _mark_psu_disconnected(self, error=None):
        monitor = self._monitor
        if monitor is not None and hasattr(monitor, "mark_psu_session_disconnected"):
            monitor.mark_psu_session_disconnected(error)
        elif self.instrument_registry is not None:
            self.instrument_registry.mark_disconnected(
                "psu", error, clear_handle=True,
            )
    def _sync_registry_sessions(self):
        """Publish replacements made by a Run All test's targeted recovery."""
        registry = self.instrument_registry
        monitor = self._monitor
        if registry is None or monitor is None:
            return
        worker = getattr(monitor, "_worker", None)
        psu = self.psu.psu_inst
        if psu is not None and not self.psu._disconnect_in_progress:
            current = registry.get("psu")
            publish = getattr(monitor, "publish_psu_session", None)
            if callable(publish):
                # Route test-side recovery through the same owner handoff as
                # monitor recovery. CAS prevents a late test cleanup from
                # replacing a session published by a newer connection path.
                published = publish(
                    psu, current.resource_manager,
                    current.resource_manager_owner or "PSUAutomation",
                    identity=current.identity, announce=False,
                    expected_generation=current.generation,
                )
                if published is None:
                    winner = registry.get("psu")
                    if winner.connected and winner.handle is not psu:
                        self.psu.bind_session(
                            winner.handle, winner.resource_manager,
                            owner=winner.resource_manager_owner,
                            io_lock=winner.io_lock or getattr(monitor, "_psu_lock", None),
                        )
            else:
                # Compatibility fallback for older monitor adapters. Keep the
                # registry metadata stable instead of clearing identity and
                # creating a misleading new session generation.
                published = registry.publish(
                    "psu", psu, resource_name=current.resource_name,
                    identity=current.identity,
                    resource_manager=current.resource_manager,
                    resource_manager_owner=current.resource_manager_owner,
                    io_lock=getattr(monitor, "_psu_lock", self.psu.psu_lock),
                    expected_generation=current.generation,
                )
                if published is not None and worker is not None:
                    worker.psu_inst = psu
                    worker.psu_session_valid = True
                    worker.psu_session_generation = published.generation
                    worker.psu_connection = published.resource_name
                    worker.psu_identity = published.identity
                    worker.device_status = getattr(worker, "device_status", {})
                    if isinstance(worker.device_status, dict):
                        worker.device_status["PSU (Power Supply)"] = True
                    managers = getattr(worker, "resource_managers", None)
                    if isinstance(managers, dict) and published.resource_manager is not None:
                        managers["psu"] = published.resource_manager
        elif self.psu._disconnect_in_progress:
            current = registry.get("psu")
            try:
                from core.crash_diagnostics import event as crash_event
                crash_event(
                    "EQUIPMENT_SELF_TEST_PSU_DISCONNECT_REQUESTED",
                    screen=self, registry=registry, owner=self.psu,
                    resource_key="psu", source="EquipmentSelfTestWorker._sync_registry_sessions",
                    previous_generation=current.generation,
                    handle_id=(hex(id(self.psu.psu_inst))
                               if self.psu.psu_inst is not None else None),
                    resource_manager_id=(hex(id(current.resource_manager))
                                         if current.resource_manager is not None else None),
                    reason="PSU reconnect failed",
                )
            except Exception:
                pass
            disconnect = getattr(monitor, "mark_psu_session_disconnected", None)
            retired = None
            if callable(disconnect):
                retired = disconnect(
                    "PSU reconnect failed",
                    expected_generation=current.generation,
                    source="EquipmentSelfTestWorker._sync_registry_sessions",
                )
            else:
                retired = registry.mark_disconnected(
                    "psu", "PSU reconnect failed",
                    expected_generation=current.generation, clear_handle=True,
                )
                if retired is not None and worker is not None:
                    worker.psu_inst = None
                    worker.psu_session_valid = False
            # PSUAutomation is only a borrower here. Do not let its stale
            # local wrapper survive the authoritative disconnected state. If
            # this callback lost the generation race, adopt the newer winner.
            winner = registry.get("psu")
            if retired is None and winner.connected:
                self.psu.bind_session(
                    winner.handle, winner.resource_manager,
                    owner=winner.resource_manager_owner,
                    io_lock=winner.io_lock or getattr(monitor, "_psu_lock", None),
                )
            else:
                self.psu.psu_inst = None
        try:
            import core.dmm_reader as dmm_module
            current = dmm_module.sync_run_all_session()
            if current is not None and worker is not None:
                worker.dmm_connection = (
                    current.handle if current.connected else None
                )
        except Exception as exc:
            print(f"[REGISTRY] DMM session sync skipped: {exc}")
        scope = getattr(self.osc_conn, "instrument", None)
        if scope is not None:
            if worker is not None:
                worker.oscilloscope_connection = scope
            current = registry.get("oscilloscope")
            registry.publish("oscilloscope", scope,
                             resource_name=getattr(scope, "resource_name", None)
                             or getattr(self.osc_conn, "resource_string", None),
                             resource_manager=getattr(self.osc_conn, "rm", None)
                             or current.resource_manager,
                             resource_manager_owner=current.resource_manager_owner or "OscilloscopeConnection")
        try:
            from devices.apx_analyzer import APX_SESSION_OWNER
            apx_state = APX_SESSION_OWNER.snapshot()
            current = registry.get("audio_analyzer")
            if (apx_state.valid and apx_state.handle is not None
                    and current.connected and current.handle is apx_state.handle):
                print(
                    f"[REGISTRY] APx session already published and owned; "
                    f"generation={current.generation}", flush=True,
                )
            elif apx_state.handle is None and current.handle is not None:
                registry.mark_disconnected(
                    "audio_analyzer", "APx session owner has no active handle",
                    expected_generation=current.generation, clear_handle=True,
                )
                print("[REGISTRY] APx disconnected: owner has no active handle", flush=True)
            else:
                print(
                    "[REGISTRY] APx recovery completed but its replacement session "
                    "is not published by the authoritative owner; leaving registry unchanged",
                    flush=True,
                )
        except Exception as exc:
            print(f"[REGISTRY] APx session sync skipped: {exc}")
        from core.stm32_commands import STM32RelayController
        ser = STM32RelayController._default_state_conn
        if ser is not None and getattr(ser, "is_open", False):
            registry.publish("istj", ser, resource_name=getattr(ser, "port", None),
                             identity="ISTJ/STM32 serial", resource_manager_owner="pyserial")
    def _resume_monitor_listeners(self):
        """
        Resumes every paused device listener, restarts DeviceMonitor's
        reconnect-poll timer, and replays any deferred Microcontroller
        status transition. Factored out of _cleanup_after_test() so the
        NORMAL completion path can defer calling this until after the
        operator has dismissed the PASS/FAIL result popup (see
        resume_after_result_shown()) — resuming it earlier re-arms
        listeners and the reconnect timer while the popup's own exec_()
        nested event loop is the first chance for anything they queue up
        (a spurious disconnect/reconnect pair right after a CH3
        power-cycle, in particular) to actually be delivered, which is
        what produced the disconnect/reconnect toast flicker landing
        right as the popup appeared. The ABORT path still calls this
        immediately (no result popup follows an abort to gate on).
        """
        _monitor = self._monitor
        if _monitor is not None:
            if self.all_devices and hasattr(_monitor, "resume_after_self_test"):
                self._sync_registry_sessions()
                _monitor.resume_after_self_test()
                try:
                    import core.dmm_reader as dmm_module
                    dmm_module.unbind_run_all_session()
                except Exception as exc:
                    print(f"[REGISTRY] DMM session unbind skipped: {exc}")
                return
            try:
                # A standalone test may have recovered PSU while its
                # listeners were paused; rebind them to the published handle.
                _monitor._rebind_listeners_to_registry()
            except Exception:
                pass
            for lst in getattr(_monitor, '_listeners', []):
                try:
                    lst.resume()
                except Exception:
                    pass
            _safe_timer_start(_monitor._reconnect_timer)
            try:
                _monitor.resume_mcu_ui_signals()    
            except Exception:
                pass
            try:
                from devices.apx_analyzer import APX_SESSION_OWNER
                from devices.device_listeners import AudioAnalyzerListener
                apx_owner = APX_SESSION_OWNER.snapshot()
                apx_session = _monitor.registry.get("audio_analyzer")
                apx_ready = bool(
                    apx_owner.valid and apx_owner.handle is not None
                    and apx_session.connected and apx_session.handle is apx_owner.handle
                )
                if (apx_ready and not any(
                        l.device_type == DeviceType.AUDIO for l in _monitor._listeners)):
                    _monitor._start(AudioAnalyzerListener())
                    was_down = "Audio Analyzer" in _monitor._disconnected_devices
                    _monitor._disconnected_devices.discard("Audio Analyzer")
                    if _monitor._worker is not None:
                        _monitor._worker.device_status["Audio Analyzer"] = True
                    if was_down:
                        _monitor.device_reconnected.emit("Audio Analyzer")
                elif not apx_ready:
                    if _monitor._worker is not None:
                        _monitor._worker.device_status["Audio Analyzer"] = False
                    _monitor._disconnected_devices.add("Audio Analyzer")
                    _monitor._retry_due["Audio Analyzer"] = _time.monotonic()
                    print(
                        "[APX CONNECT] Equipment Self Check resume blocked: "
                        "automation session is not published by the authoritative owner",
                        flush=True,
                    )
            except Exception:
                pass
            try:
                self._handback_oscilloscope()
            except Exception:
                pass
    def resume_after_result_shown(self):
        """
        Called by SelfTestDialog once the operator has dismissed the
        PASS/FAIL result popup on a normal (non-aborted) completion.
        Safe to call even if nothing was deferred — resume()/start() on
        an already-running listener/timer is a harmless no-op.
        """
        self._resume_monitor_listeners()
    def _shutdown_psu_ch1_ch2_for_abort(self) -> bool:
        """Turn CH1/CH2 OFF and verify through the authoritative PSU owner."""
        results = {}
        phase = "ABORT" if self.abort_event.is_set() else "CLEANUP"
        psu_lock = getattr(self.psu, "psu_lock", None)
        if psu_lock is None:
            self.log_signal.emit(
                f"[{phase}] PSU CH1/CH2 OFF could not be verified: shared PSU lock unavailable.",
                True,
            )
            return False

        try:
            from psu.psu_transactions import abort_shutdown_ch1_ch2
            monitor = getattr(self, "_monitor", None)
            owner = getattr(monitor, "_worker", None) if monitor is not None else None
            shared_lock = getattr(monitor, "_psu_lock", psu_lock) if monitor is not None else psu_lock
            fallback_handle = None if owner is not None else getattr(self.psu, "psu_inst", None)
            shutdown_result = abort_shutdown_ch1_ch2(
                owner, shared_lock, fallback_handle,
                on_session=lambda inst: setattr(self.psu, "psu_inst", inst),
                diagnostic=print,
            )
            results = dict(shutdown_result.channels)
        except Exception as exc:
            print(f"[{phase}] Shared PSU shutdown transaction failed: {exc}")
            results.update({channel: {"verified_off": False, "error": str(exc)}
                            for channel in (1, 2) if channel not in results})

        self._abort_psu_off_results = {
            channel: bool(result.get("verified_off"))
            for channel, result in results.items()
        }
        all_verified = len(results) == 2 and all(
            result.get("verified_off") for result in results.values()
        )
        for channel in (1, 2):
            if results.get(channel, {}).get("verified_off", False):
                print(f"[{phase}] PSU CH{channel} forced OFF and verified.", flush=True)
            else:
                self.log_signal.emit(
                    f"[{phase}] PSU CH{channel} OFF could not be verified.", True
                )
        return all_verified

    def _cleanup_after_test(self):
        """
        Idempotent final cleanup for normal completion, abort, or exception.
        It verifies CH1 and CH2 OFF under the shared PSU lock and does not
        query or change CH3. Monitor listeners remain paused until the
        result/abort UI has completed its cleanup flow.
        """
        if self._cleanup_done:
            return
        self._cleanup_done = True
        self._equipment_apx_cleanup_started = True
        # Make CH1/CH2 safe after the test sequence has stopped issuing PSU
        # commands. This transaction also runs after abort and never touches
        # CH3.
        if not self._shutdown_psu_ch1_ch2_for_abort():
            self._passed = False
        try:
            from devices.apx_analyzer import APX_IO_LOCK, get_apx_api
            apx = get_apx_api()
            if apx is not None:
                with APX_IO_LOCK:
                    apx.BenchMode.Generator.On = False
                    try:
                        apx.AudibleSignalMonitor.Enabled = False
                    except Exception:
                        pass
        except Exception:
            pass
    def _queue_popup(self, title, message, image_path, buttons, extra=None, callback=None):
        """
        Thread-safe hook so worker-thread code (e.g. dmm_reader._recover_dmm)
        can request a popup on the UI thread. Runs inside SelfTestWorker's
        QThread, so this just emits a signal — SelfTestDialog does the
        actual QDialog creation on the main thread.
        """
        self.queue_popup_signal.emit(title, message, image_path, buttons, extra, callback)
    _SELF_TEST_MAP = {
        "PSU (Power Supply)":       lambda self: self_psu.run(self),
        "Audio Analyzer":           lambda self: self_audio_analyser.run(self),
        "Microcontroller":          lambda self: self_istj.run(self),
        "DMM (Digital Multimeter)": lambda self: self_dmm.run(self),
        "Oscilloscope":             lambda self: self_oscilloscope.run(self),
        "Ethernet":                 lambda self: self_ethernet.run(self),
        "RS232":                    lambda self: self_rs232.run(self),
        "RS422":                    lambda self: self_rs422.run(self),
    }
    def _prestep_log(self, message: str, is_error: bool = False):
        """
        Pre-step diagnostic line (CH3 state/configuration, PSU/OSC handle borrow,
        ISTJ sync). In "All Devices" mode this method runs once per
        connected device, so routing these to the visible dialog would
        flood the shared log across the whole batch with repeated
        setup/sync chatter. Printed to the terminal there instead —
        still visible for debugging, just out of the operator-facing log.
        Single-device runs still show them in the dialog (briefly, until
        clear_log_signal wipes it right before the actual test starts).
        """
        if self.all_devices:
            print(f"[PRE-STEP]{' ERROR:' if is_error else ''} {message}")
        else:
            self.log_signal.emit(message, is_error)
    
    # APx-using self-tests configure and control the shared process-wide session.
    _APX_USING_DEVICES = {"Oscilloscope", "Microcontroller", "Audio Analyzer"}
    def _pre_step_ch3_and_sync(self, name: str = None):
        self._dmm_handed_back = False
        print("[PRE-STEP] Checking CH3 state, then syncing ISTJ...")
        listener_release_ok = True
        sync_ready = False
        shutdown_ok = True
        ch3_power_ready = False
        # ── Step 0: Borrow the authoritative PSU registry session when available ──
        self.psu._psu_error_handled = False
        self.psu._disconnect_in_progress = False
        self.psu._psu_ready_event.set()
        try:
            _psu_session = None
            if self._monitor is not None:
                registry = getattr(self._monitor, "registry", None)
                if registry is not None:
                    _psu_session = registry.get("psu")
                    if _psu_session.connected and _psu_session.handle is not None:
                        self.psu.bind_session(
                            _psu_session.handle, _psu_session.resource_manager,
                            owner=_psu_session.resource_manager_owner,
                            io_lock=_psu_session.io_lock or getattr(self._monitor, "_psu_lock", None),
                        )
                    else:
                        self.psu.bind_session(
                            None, _psu_session.resource_manager,
                            owner=_psu_session.resource_manager_owner,
                            io_lock=_psu_session.io_lock or getattr(self._monitor, "_psu_lock", None),
                        )
                else:
                    _monitor_worker = getattr(self._monitor, "_worker", None)
                    _handle = getattr(_monitor_worker, "psu_inst", None)
                    if _handle is not None:
                        _managers = getattr(_monitor_worker, "resource_managers", {})
                        self.psu.bind_session(
                            _handle, _managers.get("psu"),
                            owner="DeviceMonitor",
                            io_lock=getattr(self._monitor, "_psu_lock", None),
                        )
            if self.psu.psu_inst is not None:
                # Borrowed sessions share the DeviceMonitor's I/O lock.
                # No second VISA connection is created on this path.
                self._prestep_log("[PRE-STEP] PSU handle borrowed from DeviceMonitor ✓ (lock synced)", False)
                try:
                    self.psu.psu_send_command("*CLS")
                    self.abortable_sleep(0.1)
                    self.psu.psu_send_command("SYST:REM")
                    self.abortable_sleep(0.2)
                except Exception as _re:
                    self._prestep_log(f"[PRE-STEP] SYST:REM suppressed (non-fatal): {_re}", False)
            else:
                # Resolve through DeviceMonitor's owner when it exists. A
                # private VISA scan here would compete with the registry and
                # create a second ResourceManager for the same DP832.
                self._prestep_log("[PRE-STEP] No existing PSU handle — resolving through the session owner...", False)
                if self.instrument_registry is not None and self._monitor is not None:
                    session = self.instrument_registry.get("psu")
                    recovered = self.psu_host.recover_psu_session(
                        session.handle,
                        RuntimeError("No current PSU session at Equipment Self Test start"),
                    )
                    if not recovered:
                        raise RuntimeError("DeviceMonitor could not recover the PSU session")
                else:
                    self.psu.psu_inst = self.psu.find_psu()
                if self.psu.psu_inst:
                    self._prestep_log("[PRE-STEP] PSU handle opened fresh ✓", False)
                    try:
                        self.psu.psu_send_command("*CLS")
                        self.abortable_sleep(0.1)
                        self.psu.psu_send_command("SYST:REM")
                        self.abortable_sleep(0.2)
                    except Exception as _re:
                        self._prestep_log(f"[PRE-STEP] SYST:REM suppressed (non-fatal): {_re}", False)
                else:
                    self._prestep_log("[PRE-STEP] PSU not found — CH3 enable will be skipped", False)
        except Exception as e:
            self._prestep_log(f"[PRE-STEP] PSU handle open failed (non-fatal): {e}", False)
        # ── Step 0.5: Borrow existing Oscilloscope handle from DeviceMonitor ────
        # Only (re)borrow if we don't already hold a live handle. Before this
        # guard, this ran once per device in an "All Devices" pass — every
        # extra re-borrow re-queries *IDN? on a shared USB bus right before
        # the next device's own setup commands, which is what was dropping
        # the scope's comms and corrupting PSU CH1 writes that followed
        # moments later (see the DMM test reading a stale 27.21V that
        # actually belonged to the previous ISTJ voltage-relay test).
        if getattr(self, "osc_conn", None) is not None and self.osc_conn.is_connected():
            self._prestep_log(
                "[PRE-STEP] Oscilloscope already connected — skipping re-borrow",
                False,
            )
        else:
            try:
                _existing_osc = None
                _scope_session = None
                if self._monitor is not None:
                    _registry = getattr(self._monitor, "registry", None)
                    if _registry is not None:
                        _scope_session = _registry.get("oscilloscope")
                        if (_scope_session.connected
                                and _scope_session.handle is not None):
                            _existing_osc = _scope_session.handle
                    else:
                        _worker = getattr(self._monitor, '_worker', None)
                        if _worker is not None:
                            _existing_osc = getattr(_worker, 'oscilloscope_connection', None)
                if _existing_osc is not None:
                    # Stop DeviceMonitor's OscilloscopeListener so it can't race
                    # the test thread for write()/query() on the same VISA session.
                    self._monitor._remove_dead_listener(DeviceType.OSC)
                    self._monitor._disconnected_devices.discard("Oscilloscope")
                    conn = OscilloscopeConnection()
                    conn.instrument = _existing_osc
                    conn.resource_string = getattr(_existing_osc, "resource_name", None)
                    if (_scope_session is not None
                            and _scope_session.handle is _existing_osc):
                        conn.rm = _scope_session.resource_manager
                        if _scope_session.identity:
                            conn.identification = conn._parse_idn_response(
                                _scope_session.identity
                            )
                    try:
                        from devices.oscilloscope_connection import OSC_IO_LOCK
                        with OSC_IO_LOCK:
                            idn = _existing_osc.query("*IDN?").strip()
                        conn.identification = conn._parse_idn_response(idn)
                    except Exception:
                        conn.identification = None
                    self.osc_conn = conn
                    self._prestep_log(
                        "[PRE-STEP] Oscilloscope handle borrowed from DeviceMonitor ✓ (listener paused)",
                        False,
                    )
                else:
                    self._prestep_log(
                        "[PRE-STEP] No existing Oscilloscope handle — will connect on first use",
                        False,
                    )
            except Exception as e:
                self._prestep_log(f"[PRE-STEP] Oscilloscope handle borrow failed (non-fatal): {e}", False)
        # ── Step 0.6: Borrow the DMM session from DeviceMonitor ─────────────
        # dmm_reader._dmm used to be a PRIVATE second session on the same USB
        # device. Closing/reopening it killed DeviceMonitor's session, which is
        # why the DMM "reconnected" after the run. Use the monitor's session.
        try:
            import core.dmm_reader as _dmm_mod
            _mon_worker = getattr(self._monitor, "_worker", None) if self._monitor is not None else None
            _mon_dmm = getattr(_mon_worker, "dmm_connection", None) if _mon_worker is not None else None
            if _mon_dmm is not None and _dmm_mod._dmm is not _mon_dmm:
                _own_dmm = _dmm_mod._dmm
                _own_alive = False
                _own_authoritative = False
                try:
                    session = self._monitor.registry.get("dmm")
                    _own_authoritative = (
                        session.connected and session.handle is _own_dmm
                    )
                except Exception:
                    pass
                if _own_dmm is not None:
                    try:
                        with _dmm_mod._dmm_lock:
                            _own_dmm.write("*CLS")
                            _own_dmm.query("*IDN?")
                        _own_alive = True
                    except Exception:
                        _own_alive = False
                if _own_alive:
                    # A healthy session from an earlier recovery in this run —
                    # keep it. _handback_dmm() rebinds DeviceMonitor to it at
                    # the end, so closing it here would only force a rediscovery.
                    pass
                else:
                    if _own_dmm is not None:
                        if not _own_authoritative:
                            try:
                                _own_dmm.close()
                            except Exception:
                                pass
                            with _dmm_mod._dmm_lock:
                                _dmm_mod._dmm = None
                    try:
                        with _dmm_mod._dmm_lock:
                            _mon_dmm.write("*CLS")
                            _mon_dmm.query("*IDN?")
                            _dmm_mod._dmm = _mon_dmm
                        self._prestep_log("[PRE-STEP] DMM handle borrowed from DeviceMonitor ✓", False)
                    except Exception as _de:
                        self._prestep_log(f"[PRE-STEP] DMM borrow skipped — will discover on first use ({_de})", False)
        except Exception as e:
            self._prestep_log(f"[PRE-STEP] DMM handle borrow failed (non-fatal): {e}", False)
        # after
        # ── Step 0.9: Invalidate STM32RelayController's cached connection
        # Retire the cached serial handle before resynchronizing the ISTJ.
        # Release the listener before attempting the CH3 state check.
        if self._monitor is not None:
            if self._monitor._remove_dead_listener(DeviceType.MCU) is False:
                listener_release_ok = False
            self._prestep_log("[PRE-STEP] Existing ISTJ listener released ✓", False)
        # Query CH3 through PSUAutomation so each attempt uses its shared I/O
        # lock and built-in transport retry handling. Unknown is never OFF.
        ch3_state = None
        ch3_query_error = None
        for attempt in range(1, 4):
            try:
                _st = str(self.psu.psu_send_command(":OUTP? CH3")).strip().upper()
                if _st in ("1", "ON", "0", "OFF"):
                    ch3_state = _st
                    break
                ch3_query_error = f"invalid response {_st!r}"
            except TestAbortRequested:
                raise
            except Exception as _e:
                ch3_query_error = f"{type(_e).__name__}: {_e}"
            self._prestep_log(
                f"[PRE-STEP] CH3 state query attempt {attempt}/3 failed: {ch3_query_error}",
                True,
            )
            if attempt < 3:
                self.abortable_sleep(0.1)
        ch3_already_on = ch3_state in ("1", "ON")
        ch3_power_ready = ch3_already_on
        if ch3_already_on:
            self._prestep_log("[PRE-STEP] CH3 already ON — leaving it ON", False)
        elif ch3_state in ("0", "OFF"):
            # Only a valid OFF readback permits the existing safe ON setup.
            try:
                self.psu.worker_ch3_5v()
                ch3_state = str(self.psu.psu_send_command(":OUTP? CH3")).strip().upper()
                ch3_power_ready = ch3_state in ("1", "ON")
                if not ch3_power_ready:
                    self._prestep_log(
                        f"[PRE-STEP] CH3 power-on was not verified (reported: {ch3_state!r})", True
                    )
                self._prestep_log("[PRE-STEP] Waiting for ISTJ board after CH3 enable...", False)
                self._wait_for_istj_com(8.0)
            except TestAbortRequested:
                raise
            except Exception as e:
                ch3_power_ready = False
                self._prestep_log(f"[PRE-STEP] CH3 power-on failed (non-fatal): {e}", False)
        else:
            self._prestep_log(
                f"[PRE-STEP] CH3 state could not be established after retries; "
                f"not issuing ON or OFF (last error: {ch3_query_error})",
                True,
            )
        # ── Step 2.5: Release any existing Microcontroller listener's serial
        # handle before we try to open the port ourselves. pause() alone
        # leaves the port OS-locked, which is why every ISTJ sync after the
        # first successful one silently failed with the port already open.
        try:
            if self._monitor is not None:
                if self._monitor._remove_dead_listener(DeviceType.MCU) is False:
                    listener_release_ok = False
                self._prestep_log("[PRE-STEP] Existing ISTJ listener released ✓", False)
        except TestAbortRequested:
            raise
        except Exception as e:
            listener_release_ok = False
            self._prestep_log(f"[PRE-STEP] ISTJ listener release failed (non-fatal): {e}", False)
        # ── Step 3: Identify available COM ports ────────────────────────────────
        stm32_ports = []   # ← declare BEFORE the try so Step 3.5 always sees it
        try:
            import serial.tools.list_ports
            ports = serial.tools.list_ports.comports()
            for p in ports:
                desc = p.description or ""
                if any(k in desc for k in ["Bluetooth", "Wireless", "Intel", "Modem"]):
                    continue
                if (p.vid == 0x0483 or
                        "ISTJ" in desc or
                        "ST-Link" in desc or
                        "USB Serial" in desc):
                    stm32_ports.append(p.device)
            if stm32_ports:
                self._prestep_log(f"[PRE-STEP] ISTJ COM port(s) found: {', '.join(stm32_ports)}", False)
            else:
                self._prestep_log("[PRE-STEP] No ISTJ COM port found — sync may fail", False)
        except Exception as e:
            self._prestep_log(f"[PRE-STEP] COM port scan failed: {e}", False)
        # ── Step 3.5: Extra wait if no COM port found yet ────────────────────────
        if not stm32_ports:
            self._prestep_log("[PRE-STEP] No COM port found — waiting 3s more for USB enumeration...", False)
            self.abortable_sleep(3.0)
            # Re-scan once more
            try:
                import serial.tools.list_ports as _lp
                stm32_ports = [
                    p.device for p in _lp.comports()
                    if p.vid == 0x0483
                    or any(k in (p.description or "") for k in ["ISTJ", "ST-Link", "USB Serial"])
                    if not any(k in (p.description or "") for k in ["Bluetooth", "Wireless", "Intel", "Modem"])
                ]
                if stm32_ports:
                    self._prestep_log(f"[PRE-STEP] ISTJ COM port(s) found after wait: {', '.join(stm32_ports)}", False)
                else:
                    self._prestep_log("[PRE-STEP] Still no ISTJ COM port — sync will likely fail", False)
            except Exception:
                pass
# after
        try:
            if stm32_ports:
                self._prestep_log(f"[PRE-STEP] Using COM port: {stm32_ports[0]}", False)
                # Go through STM32RelayController.sync() itself rather than a
                # raw open/write/close — sync() already (a) detects and
                # clears a stale _default_state_conn if the write fails,
                # (b) reuses the live handle if one is already valid, and
                # (c) registers a fresh connection as _default_state_conn /
                # _cached_port on success. Doing our own raw open+close here
                # bypassed all of that bookkeeping, which is what caused
                # both the earlier "WriteFile...PermissionError" (stale
                # handle reused) and the later "Access is denied" (listener
                # and relay controller each opening their own handle).
                # SYNC now returns a response when the controller is already
                # synchronized too, so an empty response is a genuine failure.
                readiness = STM32RelayController.prepare_and_sync(
                    max_attempts=3,
                    delay=0.5,
                    screen=self,
                    abort_event=self.abort_event,
                    return_metadata=True,
                )
                sync_status = (
                    readiness.get("status") if isinstance(readiness, dict)
                    else readiness
                )
                sync_ok = sync_status == "SYNC_CONFIRMED"
                if sync_ok:
                    sync_ready = True
                    self._prestep_log("[PRE-STEP] ISTJ sync confirmed ✓", False)
                    if self._monitor is not None:
                        if self._monitor._restart_mcu_listener():
                            self._prestep_log("[PRE-STEP] STM32Listener restarted ✓ (ISTJ monitoring resumed)", False)
                        else:
                            self._prestep_log("[PRE-STEP] STM32Listener restart failed (non-fatal) — ISTJ may show Disconnected", True)
                    # Relay restore intentionally removed — a self test
                    # should always start from the board's own power-on
                    # default state, not whatever was left active before.
                else:
                    sync_ready = False
                    detail = (
                        readiness.get("error", "") if isinstance(readiness, dict)
                        else getattr(STM32RelayController, "_last_sync_error", "")
                    )
                    self._prestep_log(
                        "[PRE-STEP] ISTJ verified sync failed"
                        + (f": {detail}" if detail else ""), True)
            else:
                sync_ready = False
                self._prestep_log("[PRE-STEP] No COM port found — cannot sync ISTJ", False)
            _time.sleep(2)
        except TestAbortRequested:
            raise
        except Exception as e:
            sync_ready = False
            self._prestep_log(f"[PRE-STEP] ISTJ sync raised an exception: {e}", False)
            _time.sleep(2)
        # ── Step 4: Force CH1/CH2 OFF after ISTJ sync completes ──────────────────
        try:
            self.psu.psu_send_command("*CLS")
            shutdown_ok = True
            for _channel in (1, 2):
                if not self.psu.ensure_channel_off(_channel):
                    shutdown_ok = False
                    self._prestep_log(
                        f"[SAFETY] PSU CH{_channel} OFF could not be verified after ISTJ sync",
                        True,
                    )
            if shutdown_ok:
                self._prestep_log("[PRE-STEP] CH1/CH2 OFF verified after ISTJ sync", False)
        except Exception as e:
            shutdown_ok = False
            self._prestep_log(f"[PRE-STEP] CH1/CH2 forced-off after sync failed (non-fatal): {e}", False)
        return listener_release_ok and sync_ready and shutdown_ok and ch3_power_ready
    def _handback_oscilloscope(self):
        """
        Reverse of the oscilloscope borrow in _pre_step_ch3_and_sync(): give
        DeviceMonitor back ownership of the live VISA instrument by rebuilding
        its OscilloscopeListener, so normal disconnect/reconnect polling
        resumes. Called from run()/_run_single()'s finally blocks — must be
        safe to call even if nothing was ever borrowed (self.osc_conn is None).
        """
        # DMM handback shares this hook: it already runs on every exit path
        # (all-devices finally, single-device finally, resume-after-result).
        self._handback_dmm()
        _monitor = self._monitor
        if _monitor is None or self.osc_conn is None:
            return
        try:
            from devices.device_listeners import OscilloscopeListener
            inst = self.osc_conn.instrument
            if inst is not None:
                registry = self.instrument_registry
                if registry is not None:
                    current = registry.get("oscilloscope")
                    identity = current.identity
                    identification = self.osc_conn.get_identification()
                    if identification is not None:
                        identity = ",".join((
                            identification.manufacturer,
                            identification.model,
                            identification.serial_number,
                            identification.firmware_version,
                        ))
                    scope_rm = self.osc_conn.rm or current.resource_manager
                    rm_owner = (
                        current.resource_manager_owner
                        if scope_rm is current.resource_manager
                        else "OscilloscopeConnection"
                    )
                    registry.publish(
                        "oscilloscope", inst,
                        resource_name=getattr(inst, "resource_name", None)
                        or self.osc_conn.resource_string,
                        identity=identity,
                        resource_manager=scope_rm,
                        resource_manager_owner=rm_owner or "OscilloscopeConnection",
                    )
                _monitor._remove_dead_listener(DeviceType.OSC)
                _monitor._start(OscilloscopeListener(inst))
                _monitor._tracked_instance_ids["Oscilloscope"] = id(inst)
                _monitor._disconnected_devices.discard("Oscilloscope")
                if _monitor._worker is not None:
                    _monitor._worker.device_status["Oscilloscope"] = True
            print("[HANDBACK] Oscilloscope handle returned to DeviceMonitor ✓", flush=True)
        except Exception as e:
            self.log_signal.emit(f"[HANDBACK] Oscilloscope handback failed (non-fatal): {e}", False)
        finally:
            self.osc_conn = None
            
    @staticmethod
    def _istj_com_ports():
        """Same ISTJ COM filter used by Step 3 of the pre-step."""
        import serial.tools.list_ports
        out = []
        for p in serial.tools.list_ports.comports():
            desc = p.description or ""
            if any(k in desc for k in ["Bluetooth", "Wireless", "Intel", "Modem"]):
                continue
            if p.vid == 0x0483 or "ISTJ" in desc or "ST-Link" in desc or "USB Serial" in desc:
                out.append(p.device)
        return out
    
    def _handback_dmm(self):
        """
        Give DeviceMonitor the DMM session the self-test is actually using.
        No-op when the self-test is still on the monitor's own session
        (the normal case after the DMM borrow in the pre-step). Only acts
        when recovery replaced the session mid-run, so the listener is not
        left polling a dead handle (which showed up as a DMM reconnect).
        """
        _monitor = self._monitor
        if _monitor is None or self._dmm_handed_back:
            return
        try:
            import core.dmm_reader as _dmm_mod
            from devices.device_listeners import DMMListener
            _worker = _monitor._worker
            if _worker is None:
                return
            # Nothing to hand back if the DMM was never part of this run.
            if _dmm_mod._dmm is None and getattr(_worker, "dmm_connection", None) is None:
                return
            # Detach DeviceMonitor's DMM listener FIRST. It was paused for the
            # run and may hold a handle the self-test closed; once resumed it
            # would query that dead handle and raise "DMM disconnected".
            _monitor._remove_dead_listener(DeviceType.DMM)
            inst = _dmm_mod._dmm
            if inst is not None:
                status_clear_failed = False
                try:
                    with _dmm_mod._dmm_lock:
                        try:
                            inst.write("*CLS")
                        except Exception:
                            status_clear_failed = True
                            raise
                        inst.query("*IDN?")
                except Exception:
                    try:
                        session = _monitor.registry.get("dmm")
                        is_authoritative = (
                            session.connected and session.handle is inst
                        )
                    except Exception:
                        is_authoritative = False
                    if status_clear_failed and is_authoritative:
                        self.log_signal.emit(
                            "[HANDBACK] DMM *CLS failed; preserving the authoritative session",
                            True,
                        )
                    else:
                        try:
                            inst.close()
                        except Exception:
                            pass
                        with _dmm_mod._dmm_lock:
                            _dmm_mod._dmm = None
                        inst = None
            if inst is None and _dmm_mod._selftest_discover_rigol_usb(self):
                inst = _dmm_mod._dmm
            if inst is None:
                # DMM genuinely unreachable — report it; DeviceMonitor's own
                # reconnect poll takes over from here.
                _worker.dmm_connection = None
                _monitor._on_disconnected(DeviceType.DMM, "DMM disconnected (VISA lost)")
                return
            _worker.dmm_connection = inst
            _monitor._start(DMMListener(inst))
            _monitor._tracked_instance_ids["DMM (Digital Multimeter)"] = id(inst)
            _monitor._disconnected_devices.discard("DMM (Digital Multimeter)")
            _worker.device_status["DMM (Digital Multimeter)"] = True
            self._dmm_handed_back = True
            print("[HANDBACK] DMM handle returned to DeviceMonitor ✓", flush=True)
        except Exception as e:
            self.log_signal.emit(f"[HANDBACK] DMM handback failed (non-fatal): {e}", False)
    def _wait_for_istj_com(self, max_s: float, settle_s: float = 1.5):
        """CH3 STATE-AWARE: poll for the ISTJ COM port instead of a blind fixed
        wait. Returns as soon as the port appears (plus a short settle so the
        board's USB-serial is usable), or after max_s. Abortable."""
        waited = 0.0
        while waited < max_s:
            try:
                if self._istj_com_ports():
                    self.abortable_sleep(settle_s)
                    return True
            except Exception:
                pass
            self.abortable_sleep(0.25)
            waited += 0.25
        return False
    
    _PRE_STEP_DEVICES      = {"Oscilloscope", "Microcontroller", "DMM (Digital Multimeter)", "Audio Analyzer","PSU (Power Supply)"}
    
    
    def _run_all_device_tests(self):
        """Run selected tests after one invocation-scoped shared pre-step."""
        selected = list(self.connected_devices)
        dependent = [name for name in selected if name in self._PRE_STEP_DEVICES]
        shared_pre_step_done = False
        if dependent:
            # The shared pre-step also retires stale APx state for APx users.
            # Choose an APx-dependent selection if present, while invoking the
            # shared preparation only once for this Run All invocation.
            prep_name = next(
                (name for name in dependent if name in self._APX_USING_DEVICES),
                dependent[0],
            )
            self.check_abort()
            self._record_initialization_stage(
                "shared ISTJ/PSU pre-step", "started", device_name=prep_name,
            )
            if self._pre_step_ch3_and_sync(prep_name) is False:
                self._passed = False
                self.log_signal.emit(
                    "[ERROR] Shared ISTJ pre-step failed; dependent device tests were skipped.",
                    True,
                )
            else:
                self._record_initialization_stage(
                    "shared ISTJ/PSU pre-step", "completed", device_name=prep_name,
                )
                self.check_abort()
                self.abortable_sleep(2)
                shared_pre_step_done = True
        for name in selected:
            if name in dependent and not shared_pre_step_done:
                continue
            self._record_initialization_stage("device test", "started", device_name=name)
            self._run_single(
                name,
                manage_listeners=False,
                shared_pre_step_done=shared_pre_step_done,
            )
            self._record_initialization_stage("device test", "completed", device_name=name)
            # Preserve the per-device safety barrier. Final cleanup performs
            # one additional unconditional, independently verified shutdown.
            if not self._force_psu_ch1_ch2_off():
                self._passed = False
                self.log_signal.emit(
                    f"[SAFETY] CH1/CH2 OFF could not be verified after {name}; "
                    "remaining device tests were stopped.", True,
                )
                break
        return (shared_pre_step_done or not dependent) and self._passed
    def _run_single(
        self, name: str, manage_listeners: bool = True,
        shared_pre_step_done: bool = False,
    ):
        _monitor = self._monitor
        self._current_device_name = name   # SELF-TEST ABORT SAFETY (tracking only)
        self._record_initialization_stage("device test setup", "started", device_name=name)
        self.check_abort()
        # ── Guard against a stale set() from a previous popup/device in this
        # run — without this, the very next operator popup's .wait() call can
        # return instantly, letting the test proceed before the operator has
        # clicked OK.
        self._operator_event.clear()
        if manage_listeners and _monitor is not None:
            for lst in getattr(_monitor, '_listeners', []):
                try:
                    lst.pause()
                except Exception:
                    pass
            # Set suppression BEFORE requesting the timer stop — the flag
            # write is synchronous and visible to the main thread
            # immediately, unlike QMetaObject.invokeMethod's QueuedConnection,
            # which only guarantees the stop will eventually be processed,
            # not that it already has been by the time this thread proceeds.
            _monitor._suppress_mcu_ui_signals = True
            _safe_timer_stop(_monitor._reconnect_timer)
            self.log_signal.emit("[SELF-TEST] Device listeners paused for self-test", False)
        try:
            if name == "DMM (Digital Multimeter)":
                self._record_initialization_stage("DMM session binding", "started", device_name=name)
                self._bind_dmm_registry_session()
                self._record_initialization_stage("DMM session binding", "completed", device_name=name)
            # CH3 5V + ISTJ sync — devices that talk to the board.
            if name in self._PRE_STEP_DEVICES and not shared_pre_step_done:
                if self._pre_step_ch3_and_sync(name) is False:
                    self._passed = False
                    self.log_signal.emit(
                        f"[ERROR] Shared ISTJ pre-step failed; {name} self-test was skipped.",
                        True,
                    )
                    return
                self.check_abort()
                self.abortable_sleep(2)
# after
# after
            self.check_abort()
            fn = self._SELF_TEST_MAP.get(name)
            if fn:
                # ── Only clear for a single-device run. In "All Devices"
                # mode this method runs once per connected device — clearing
                # here would wipe every earlier device's result out of the
                # visible log each time the next one starts. Pre-step noise
                # is kept out of the visible log a different way in that
                # mode (see _prestep_log below), so nothing needs wiping.
                if not self.all_devices:
                    self.clear_log_signal.emit()
                self._record_initialization_stage("test module invocation", "started", device_name=name)
                fn(self)
                self._record_initialization_stage("test module invocation", "completed", device_name=name)
                if not self.all_devices:
                    self._begin_completion_cleanup()
            else:
                self.log_signal.emit(f"[SKIP]    No self-test defined for {name}.", False)
        except TestAbortRequested:
            self.log_signal.emit(f"[ABORT]   {name} self-test cancelled by operator", False)
            self._passed = False
            raise   # propagate so run()'s outer handler logs the overall abort once
        except Exception as e:
            import traceback as _traceback
            try:
                from core.crash_diagnostics import event as _crash_event
                _crash_event(
                    "EQUIPMENT_SELF_TEST_DEVICE_EXCEPTION", screen=self,
                    mode=f"Equipment Self Test / {name}",
                    registry=self.instrument_registry, owner=self.psu,
                    device=name, exception_type=type(e).__name__,
                    stage=self._initialization_stage,
                    exception_message=str(e), traceback=_traceback.format_exc(),
                )
            except Exception:
                pass
            self.log_signal.emit(f"[ERROR]   {name} self-test raised: {e}", True)
            self._passed = False
        finally:
            if self.all_devices:
                self._sync_registry_sessions()
            if manage_listeners and _monitor is not None:
                # Keep the MCU listener and reconnect timer paused through
                # final CH1/CH2 cleanup. The dialog resumes monitoring only
                # after the result or abort cleanup has finished.
                self._handback_oscilloscope()
                print(
                    "[SELF-TEST] Non-MCU device sessions handed back; monitoring resumes after cleanup",
                    flush=True,
                )
            if name == "DMM (Digital Multimeter)" and not self.all_devices:
                try:
                    import core.dmm_reader as _dmm_mod
                    _dmm_mod.unbind_run_all_session()
                except Exception as exc:
                    print(f"[REGISTRY] DMM session unbind skipped: {exc}")
            
class SerialTerminalDialog(QDialog):
    """
    Interactive RS232/RS422 serial console.
    Step 1: pick COM port -> Connect
    Step 2: send ASCII, view TX/RX log -> Save Log as PDF / Abort Test
    """
    def __init__(self, iface_name: str, parent=None):
        super().__init__(parent)
        self.iface_name = iface_name          # "RS232" or "RS422"
        self.module = self_rs232 if iface_name == "RS232" else self_rs422
        self.ser = None
        self.log_lines = []
        self.test_completed = False
        self.test_result = "PASS"
        self.overall_result = "PASS"   # tracks worst-case across all sends this session
        # ── Self-test report setup (mirrors SelfTestDialog) ─────────────
        try:
            create_self_test_report(_report_name(iface_name))
        except Exception as _e:
            print(f"[SERIAL TEST] Report setup failed (non-fatal): {_e}")
        self.setWindowTitle(f"Serial Line Configuration – {iface_name}")
        from core.screen_utils import responsive_size
        self.setMinimumSize(420, 460)
        self.resize(responsive_size(0.30, 0.62, min_w=440, min_h=480, max_w=620, max_h=720))
        self.setStyleSheet("""
            QDialog { background-color: #ffffff; }
            QLabel  { color: #1a1a1a; background: transparent; border: none; padding: 0px; margin: 0px; }
        """)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 20)
        outer.setSpacing(14)
        # ── Title row: circular network icon + title/subtitle ──────────
        title_row = QHBoxLayout()
        title_row.setSpacing(12)
        badge = self._circle_icon(48, "#1976d2")
        title_row.addWidget(badge, 0, Qt.AlignTop)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title_lbl = QLabel(f"{iface_name} Test")
        title_lbl.setFont(QFont("Arial", 16, QFont.Bold))
        title_lbl.setStyleSheet("color:#0d1b3e; border:none; background:transparent;")
        title_col.addWidget(title_lbl)
        subtitle_lbl = QLabel("Select a serial port and establish a connection to start testing.")
        subtitle_lbl.setFont(QFont("Arial", 9))
        subtitle_lbl.setStyleSheet("color:#6b7280; border:none; background:transparent;")
        title_col.addWidget(subtitle_lbl)
        title_row.addLayout(title_col, 1)
        outer.addLayout(title_row)
        # ── Card 1: SERIAL PORT TO CONNECT ──────────────────────────────
        card1 = self._make_card()
        card1_layout = card1.layout()
        card1_layout.addLayout(self._section_header("SERIAL PORT TO CONNECT", "#1976d2"))
        line_lbl = QLabel("Serial Port")
        line_lbl.setFont(QFont("Arial", 10, QFont.Bold))
        line_lbl.setStyleSheet("color:#1a1a1a; border:none; background:transparent;")
        card1_layout.addWidget(line_lbl)
        self.port_combo = QComboBox()
        self.port_combo.setMinimumHeight(42)
        self.port_combo.setFont(QFont("Arial", 11, QFont.Bold))
        self.port_combo.addItems(["COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "Custom"])
        self.port_combo.setCurrentText("COM1")
        self.port_combo.view().setStyleSheet("""
            QListView {
                background-color: #ffffff; color: #0d1b3e;
                outline: none;
            }
            QListView::item {
                padding: 8px 12px; border: none;
            }
            QListView::item:hover {
                background-color: #1976d2; color: #ffffff;
            }
            QListView::item:selected {
                background-color: #1565c0; color: #ffffff;
            }
        """)
        self.port_combo.setStyleSheet("""
            QComboBox {
                background-color: #ffffff; color: #0d1b3e;
                border: 2px solid #1976d2; border-radius: 8px; padding: 4px 12px;
            }
            QComboBox::drop-down { border: none; width: 28px; }
        """)
        card1_layout.addWidget(self.port_combo)
        self.custom_box = QFrame()
        self.custom_box.setStyleSheet("QFrame { border: 1px solid #e0e0e0; border-radius: 8px; background:#fafbfc; }")
        custom_layout = QVBoxLayout(self.custom_box)
        custom_layout.setContentsMargins(14, 12, 14, 12)
        custom_layout.setSpacing(6)
        custom_lbl = QLabel("Custom Serial Port")
        custom_lbl.setFont(QFont("Arial", 10, QFont.Bold))
        custom_lbl.setStyleSheet("border:none; background:transparent;")
        custom_layout.addWidget(custom_lbl)
        self.custom_edit = QLineEdit()
        self.custom_edit.setPlaceholderText("COM1")
        self.custom_edit.setMinimumHeight(38)
        self.custom_edit.setFont(QFont("Arial", 10))
        self.custom_edit.setStyleSheet("""
            QLineEdit { background-color: #ffffff; color: #0d1b3e;
                        border: 1px solid #c8d4e0; border-radius: 6px; padding: 6px 10px; }
        """)
        custom_layout.addWidget(self.custom_edit)
        hint = QLabel('ℹ  Select "Custom" from the dropdown above to enter a custom serial port.')
        hint.setFont(QFont("Arial", 9))
        hint.setStyleSheet("color:#1976d2; border:none; background:transparent;")
        hint.setWordWrap(True)
        custom_layout.addWidget(hint)
        card1_layout.addWidget(self.custom_box)
        self.custom_box.setVisible(False)
        self.port_combo.currentTextChanged.connect(
            lambda t: self.custom_box.setVisible(t == "Custom")
        )
        self.connect_btn = QPushButton("  Connect")
        network_icon_path = RESOURCES_DIR / "link.png"
        if network_icon_path.exists():
            self.connect_btn.setIcon(QIcon(str(network_icon_path)))
            self.connect_btn.setIconSize(QSize(18, 18))
        self.connect_btn.setMinimumHeight(44)
        self.connect_btn.setFont(QFont("Arial", 11, QFont.Bold))
        self.connect_btn.setCursor(Qt.PointingHandCursor)
        self.connect_btn.setStyleSheet("""
            QPushButton { background:#1976d2; color:white; border-radius:8px; border:none; }
            QPushButton:hover { background:#1565c0; }
            QPushButton:pressed { background:#0d47a1; }
        """)
        self.connect_btn.clicked.connect(self._on_connect)
        card1_layout.addWidget(self.connect_btn)
        outer.addWidget(card1)
        # ── Card 2: COMMUNICATION ────────────────────────────────────────
        card2 = self._make_card()
        card2_layout = card2.layout()
        card2_layout.addLayout(self._section_header("COMMUNICATION", "#1976d2", icon_text="💬"))
        input_lbl = QLabel("Input")
        input_lbl.setFont(QFont("Arial", 10, QFont.Bold))
        input_lbl.setStyleSheet("border:none; background:transparent;")
        card2_layout.addWidget(input_lbl)
        input_row = QFrame()
        input_row.setStyleSheet("""
            QFrame { background-color: #ffffff; border: 1px solid #c8d4e0; border-radius: 8px; }
        """)
        input_row_layout = QHBoxLayout(input_row)
        input_row_layout.setContentsMargins(4, 2, 4, 2)
        input_row_layout.setSpacing(4)
        self.input_edit = QLineEdit()
        self.input_edit.setMaxLength(8)   # hard UI limit — matches 8-bit frame constraint
        self.input_edit.setPlaceholderText("Enter your message (max 8 chars)")
        self.input_edit.setMinimumHeight(40)
        self.input_edit.setFont(QFont("Arial", 11))
        self.input_edit.setStyleSheet("""
            QLineEdit { background-color: transparent; color: #0d1b3e; border: none; padding: 4px 10px; }
        """)
        self.input_edit.returnPressed.connect(self._on_send)
        input_row_layout.addWidget(self.input_edit, 1)
        self.send_btn = QPushButton("➤")
        self.send_btn.setFixedSize(38, 38)
        self.send_btn.setFont(QFont("Arial", 12, QFont.Bold))
        self.send_btn.setCursor(Qt.PointingHandCursor)
        self.send_btn.setStyleSheet("""
            QPushButton { background:transparent; color:#1976d2; border:none; }
            QPushButton:hover { color:#0d47a1; }
        """)
        self.send_btn.clicked.connect(self._on_send)
        input_row_layout.addWidget(self.send_btn)
        card2_layout.addWidget(input_row)
        display_lbl = QLabel("Display")
        display_lbl.setFont(QFont("Arial", 10, QFont.Bold))
        display_lbl.setStyleSheet("border:none; background:transparent;")
        card2_layout.addWidget(display_lbl)
        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setPlaceholderText("Display will appear here...")
        self.log_box.setFont(QFont("Consolas", 10))
        self.log_box.setMinimumHeight(200)
        self.log_box.setStyleSheet("""
            QTextEdit { background-color: #0d0f1a; color: #cdd6f4;
                        border: 1px solid #313244; border-radius: 8px; padding: 8px; }
        """)
        card2_layout.addWidget(self.log_box, 1)
        outer.addWidget(card2, 1)
        # ── Bottom buttons — 50/50 split ─────────────────────────────────
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self.cancel_btn = QPushButton("✕   Cancel")
        self.cancel_btn.setMinimumHeight(46)
        self.cancel_btn.setFont(QFont("Arial", 11, QFont.Bold))
        self.cancel_btn.setCursor(Qt.PointingHandCursor)
        self.cancel_btn.setStyleSheet("""
            QPushButton {
                background: #1976D2;
                color: white;
                border: none;
                border-radius: 8px;
            }
            QPushButton:hover {
                background: #1565C0;
            }
            QPushButton:pressed {
                background: #0D47A1;
            }
        """)
        self.cancel_btn.clicked.connect(self.close)
        btn_row.addWidget(self.cancel_btn, 1)
        self.save_btn = QPushButton("Save Log as PDF")
        self.save_btn.setMinimumHeight(46)
        self.save_btn.setFont(QFont("Arial", 11, QFont.Bold))
        self.save_btn.setCursor(Qt.PointingHandCursor)
        self.save_btn.setVisible(False)
        self.save_btn.setStyleSheet("""
            QPushButton { background:#1976d2; color:white; border-radius:8px; border:none; }
            QPushButton:hover { background:#1565c0; }
        """)
        self.save_btn.clicked.connect(self._save_pdf)
        btn_row.addWidget(self.save_btn, 1)
        self.abort_btn = QPushButton("⛔   Abort")
        self.abort_btn.setMinimumHeight(46)
        self.abort_btn.setFont(QFont("Arial", 11, QFont.Bold))
        self.abort_btn.setCursor(Qt.PointingHandCursor)
        self.abort_btn.setVisible(False)
        self.abort_btn.setStyleSheet("""
            QPushButton { background:#e53935; color:white; border-radius:8px; border:none; }
            QPushButton:hover { background:#c62828; }
        """)
        self.abort_btn.clicked.connect(self.close)
        btn_row.addWidget(self.abort_btn, 1)
        outer.addLayout(btn_row)
    # ------------------------------------------------------------------
    def _circle_icon(self, size: int, bg_color: str) -> QLabel:
        lbl = QLabel()
        lbl.setFixedSize(size, size)
        lbl.setAlignment(Qt.AlignCenter)
        lbl.setStyleSheet(f"""
            QLabel {{
                background-color: {bg_color};
                border-radius: {size // 2}px;
                border: none;
            }}
        """)
        icon_path = RESOURCES_DIR / "network.png"
        if icon_path.exists():
            pix = QPixmap(str(icon_path))
            if not pix.isNull():
                inner = int(size * 0.5)
                lbl.setPixmap(pix.scaled(inner, inner, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        return lbl
    def _make_card(self) -> QFrame:
        card = QFrame()
        card.setStyleSheet("""
            QFrame { background-color: #ffffff; border: 1px solid #e0e0e0; border-radius: 12px; }
        """)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(18, 16, 18, 16)
        card_layout.setSpacing(8)
        return card
    def _section_header(self, text: str, color: str, icon_text: str = None) -> QVBoxLayout:
        wrap = QVBoxLayout()
        wrap.setSpacing(6)
        row = QHBoxLayout()
        row.setSpacing(8)
        icon_lbl = QLabel()
        icon_lbl.setFixedSize(26, 26)
        icon_lbl.setAlignment(Qt.AlignCenter)
        icon_lbl.setStyleSheet(f"background-color:{color}; border-radius:13px; color:white; border:none;")
        if icon_text:
            icon_lbl.setText(icon_text)
            icon_lbl.setFont(QFont("Arial", 10))
        else:
            icon_path = RESOURCES_DIR / "network.png"
            if icon_path.exists():
                pix = QPixmap(str(icon_path))
                if not pix.isNull():
                    icon_lbl.setPixmap(pix.scaled(14, 14, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        row.addWidget(icon_lbl, 0)
        title_lbl = QLabel(text)
        title_lbl.setFont(QFont("Arial", 11, QFont.Bold))
        title_lbl.setStyleSheet(f"color:{color}; border:none; background:transparent;")
        row.addWidget(title_lbl, 1)
        wrap.addLayout(row)
        underline = QFrame()
        underline.setFixedHeight(1)
        underline.setStyleSheet(f"background-color:{color}; border:none;")
        wrap.addWidget(underline)
        return wrap
    def _selected_port(self) -> str:
        text = self.port_combo.currentText()
        if text == "Custom":
            return self.custom_edit.text().strip() or "COM1"
        return text
    def _on_connect(self):
        port = self._selected_port()
        try:
            self.ser = self.module.open_connection(port)
        except Exception as e:
            QMessageBox.warning(self, "Connection Failed", f"Could not open {port}:\n\n{e}")
            return
        self._append(f"[CONNECT] {self.iface_name} connected on {port} "
                     f"(9600-8-N-1, flow control: none)")
        self.port_combo.setEnabled(False)
        self.custom_edit.setEnabled(False)
        self.input_edit.setFocus()
        self.cancel_btn.setVisible(False)
        self.connect_btn.setVisible(False)
        self.save_btn.setVisible(True)
        self.abort_btn.setVisible(True)
    def _on_send(self):
        if not (self.ser and self.ser.is_open):
            QMessageBox.warning(
                self, "Not Connected",
                "Serial port is not connected. Click Connect before sending data."
            )
            return
        text = self.input_edit.text()
        if not text:
            return
        self.input_edit.clear()
        try:
            tx, rx, result = self.module.send_and_receive(self.ser, text)
            self._append(f"TX >> {tx}")
            self._append(f"RX << {rx}" if rx else "RX << (no response)")
            self._append(f"[RESULT] {result}", is_error=(result == "FAIL"))
            self.test_result = result
            if result == "FAIL":
                self.overall_result = "FAIL"
        except ValueError as ve:
            self._append(f"[ERROR] {ve}", True)
            QMessageBox.warning(self, "TX Length Error", str(ve))
        except Exception as e:
            self._append(f"[ERROR] Send/receive failed: {e}", True)
            
    def _append(self, text: str, is_error: bool = False):
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}]  {text}"
        self.log_lines.append(line)
        color = "#ef5350" if is_error else ("#89dceb" if text.startswith("RX") else
                 "#a6e3a1" if text.startswith("TX") else "#f9e2af")
        cursor = self.log_box.textCursor()
        cursor.movePosition(cursor.End)
        fmt = self.log_box.currentCharFormat()
        fmt.setForeground(QColor(color))
        cursor.insertText(line + "\n", fmt)
        self.log_box.setTextCursor(cursor)
        self.log_box.ensureCursorVisible()
        
    
    def _save_pdf(self):
        from core.paths import LOGS_PDF_DIR
        result = "PASS"
        date_part = datetime.now().strftime("%d%m%Y_%H%M")
        pdf_path = LOGS_PDF_DIR / f"SELF_{self.iface_name}_{result}_{date_part}_LOG.pdf"
        c = rl_canvas.Canvas(str(pdf_path), pagesize=A4)
        w, h = A4
        c.setFont("Helvetica-Bold", 14)
        c.setFillColor(colors.HexColor("#1a5da8"))
        c.drawString(40, h - 50, f"Serial Terminal Log – {self.iface_name}")
        c.setFont("Courier", 9)
        y = h - 90
        for line in self.log_lines:
            if y < 50:
                c.showPage()
                y = h - 40
                c.setFont("Courier", 9)
            c.setFillColor(colors.HexColor("#333333"))
            c.drawString(40, y, line)
            y -= 14
        c.save()
        _LogSavedPopup(pdf_path.name, parent=self).exec_()
    def closeEvent(self, event):
        self.module.close_connection(self.ser)
        self.test_completed = True
        try:
            finalize_self_test_report(
                _report_name(self.iface_name), self.overall_result, self.log_lines
            )
        except Exception as e:
            print(f"[SERIAL TEST] finalize failed (non-fatal): {e}")
        event.accept()
        self.done(QDialog.Accepted)
                    
import re as _re_mod
_REAL_FAIL_RE = _re_mod.compile(r'\bFAIL(?:ED|URE)?\b|✗|❌')
_NOISE_TAGS = ("[PRE-STEP]", "[HANDBACK]", "[SELF-TEST]", "[SAFETY]")
def _scan_verdict(lines):
    """Return (has_fail, has_pass), judged only from the first
    '...COMMENCING <device> SELF TEST...' line onward. Everything before it
    (SELF-TEST/PRE-STEP chatter, [INIT], [SKIP]) is ignored.
    Returns (False, False) if no COMMENCING line was ever logged, so the
    caller falls back to the worker's own verdict."""
    start = None
    for i, ln in enumerate(lines):
        up = ln.upper()
        if "COMMENCING" in up and "SELF TEST" in up:
            start = i
            break
    if start is None:
        return False, False
    has_fail = has_pass = False
    for ln in lines[start:]:
        if any(t in ln for t in _NOISE_TAGS):
            continue                      # housekeeping lines never decide the verdict
        up = ln.upper()
        if _REAL_FAIL_RE.search(up):
            has_fail = True
        if "PASS" in up or "✅" in up or "✓" in up:
            has_pass = True
    return has_fail, has_pass
class PSURecoveryDialog(QDialog):
    """Operator-assisted retry UI for an active Equipment Self Check PSU loss."""

    def __init__(self, request, parent=None):
        super().__init__(parent)
        self.request = request
        self._closing_for_result = False
        self._cancel_sent = False
        self.setWindowTitle("PSU Connection Lost")
        self.setWindowModality(Qt.ApplicationModal)
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)
        self.setMinimumWidth(520)
        self.setStyleSheet("QDialog { background:#ffffff; } QLabel { color:#202124; }")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        title = QLabel("PSU Connection Lost")
        title.setFont(QFont("Arial", 15, QFont.Bold))
        layout.addWidget(title)
        message = QLabel(
            "Communication with the Rigol DP832 Power Supply has been lost. "
            "Automatic recovery was unsuccessful."
        )
        message.setWordWrap(True)
        layout.addWidget(message)
        instructions = QLabel(
            "<b>Please check the following before retrying:</b><br>"
            "1. Ensure the Rigol DP832 power supply is switched ON.<br>"
            "2. Check that the USB cable is properly connected at both ends.<br>"
            "3. Verify that the USBTMC interface is recognized by Windows Device Manager.<br>"
            "4. Ensure the instrument is ready for VISA communication.<br>"
            "5. After correcting the connection, click Retry Connection."
        )
        instructions.setWordWrap(True)
        layout.addWidget(instructions)
        self.status_label = QLabel("Automatic recovery failed.")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(
            "background:#fff3e0; color:#8d4b00; border:1px solid #ffb74d; "
            "border-radius:4px; padding:8px;"
        )
        layout.addWidget(self.status_label)
        self.detail_label = QLabel()
        self.detail_label.setWordWrap(True)
        self.detail_label.setStyleSheet("color:#666666;")
        self.detail_label.setVisible(False)
        layout.addWidget(self.detail_label)
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 8, 0, 0)
        buttons.setSpacing(12)
        buttons.setSizeConstraint(QLayout.SetMinimumSize)
        self.retry_button = QPushButton("Retry Connection")
        self.cancel_button = QPushButton("Cancel Self Check")
        for button in (self.retry_button, self.cancel_button):
            button.setFixedHeight(40)
            button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.retry_button.setDefault(True)
        self.retry_button.clicked.connect(self._retry)
        self.cancel_button.clicked.connect(self._cancel)
        self.retry_button.setStyleSheet(
            "QPushButton { background:#1976d2;color:white;padding:8px 14px;border:0;border-radius:4px; }"
        )
        self.cancel_button.setStyleSheet(
            "QPushButton { background:#c62828;color:white;padding:8px 14px;border:0;border-radius:4px; }"
        )
        buttons.addWidget(self.retry_button, 0, Qt.AlignLeft | Qt.AlignVCenter)
        buttons.addStretch(1)
        buttons.addWidget(self.cancel_button, 0, Qt.AlignRight | Qt.AlignVCenter)
        layout.addLayout(buttons)
        self.request.status_changed.connect(self._status_changed)
        self._status_changed("Automatic recovery was unsuccessful.", "")

    def _retry(self):
        self.retry_button.setEnabled(False)
        self.status_label.setText("Checking PSU connection...")
        self.request.choose_retry()

    def _cancel(self):
        if not self._cancel_sent:
            self._cancel_sent = True
            self.request.choose_cancel()
        self.reject()

    @pyqtSlot(str, str)
    def _status_changed(self, status, detail):
        if status == "PSU reconnected successfully":
            self._closing_for_result = True
            self.status_label.setText(status)
            self.detail_label.clear()
            self.retry_button.setEnabled(False)
            self.cancel_button.setEnabled(False)
            QTimer.singleShot(350, self.accept)
            return
        self.status_label.setText(status)
        # The full error stays on PSURecoveryRequest and in technical logs.
        # VISA codes, resource names and stack details are not operator UI.
        self.detail_label.clear()
        self.detail_label.setVisible(False)
        self.retry_button.setEnabled(True)

    def closeEvent(self, event):
        if not self._closing_for_result and not self._cancel_sent:
            self._cancel_sent = True
            self.request.choose_cancel()
        event.accept()
        self.reject()


class SelfTestDialog(QDialog):
    """
    Popup for running self-test on one or all devices.
    Runs real device modules via SelfTestWorker thread.
    """
    def __init__(
        self,
        device_name: str,
        parent=None,
        all_devices: bool = False,
        connected_devices: list = None,
        skipped_devices: list = None,
        display_name: str = None,
        
    ):
        super().__init__(parent)
        crash_event("SCREEN_CREATED", screen=self, screen_kind="EquipmentSelfTestDialog")
        self.destroyed.connect(lambda _obj=None, name="EquipmentSelfTestDialog", sid=hex(id(self)):
                               crash_event("SCREEN_DESTROYED", screen_kind=name, screen_id=sid))
        self.device_name = device_name
        self.display_name = display_name or device_name
        self.all_devices = all_devices
        self.log_lines = []
        self.test_completed = False
        self.test_result = "PASS"   # default; overwritten in _on_done
        # ── Self-test report + log setup ──────────────────────────────────
        _report_device = "All_Devices" if all_devices else _report_name(device_name)
        try:
            self._st_report_path = create_self_test_report(_report_device)
            self._st_log_path    = create_self_test_log(_report_device)
        except Exception as _e:
            print(f"[SELF-TEST] Report/log setup failed (non-fatal): {_e}")
            self._st_report_path = None
            self._st_log_path    = None
        connected_devices = connected_devices or []
        skipped_devices   = skipped_devices   or []
        self.setWindowTitle(f"Self Test Run – {self.display_name}")
        from core.screen_utils import responsive_size
        self.setMinimumSize(760, 520)
        self.resize(responsive_size(0.65, 0.8, min_w=820, min_h=560, max_w=1500, max_h=1000))
        self.setWindowModality(Qt.NonModal)
        self.setStyleSheet("""
            QDialog { background-color: #ffffff; }
            QLabel  { color: #1a1a1a; background: transparent; border: none; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)
        title = QLabel(f"{'Full System' if all_devices else self.display_name} – Self Test")
        title.setFont(QFont("Consolas", 12, QFont.Bold))
        title.setStyleSheet("color:#1a5da8;")
        layout.addWidget(title)
        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setFont(QFont("Consolas", 9))
        self.log_box.setStyleSheet("""
            QTextEdit {
                background-color: #11111b;
                color: #a6e3a1;
                border: 1px solid #313244;
                border-radius: 6px;
                padding: 8px;
            }
        """)
        layout.addWidget(self.log_box, 1)
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self.save_btn = QPushButton("Save Log as PDF")
        self.save_btn.setEnabled(False)
        self.save_btn.setMinimumWidth(160)
        self.save_btn.setMinimumHeight(36)
        self.save_btn.setFont(QFont("Arial", 9, QFont.Bold))
        self.save_btn.setStyleSheet("""
            QPushButton {
                background-color: #1976d2; color: white;
                border-radius: 4px; padding: 8px 14px; border: none;
            }
            QPushButton:hover  { background-color: #1565c0; }
            QPushButton:disabled { background-color: #555; color: #999; }
        """)
        self.save_btn.clicked.connect(self._save_pdf)
        btn_row.addWidget(self.save_btn)
        # In SelfTestDialog.__init__, replace the close_btn block:
        self.close_btn = QPushButton("Abort Test")
        self.close_btn.setMinimumWidth(100)
        self.close_btn.setMinimumHeight(36)
        self.close_btn.setEnabled(True)          # ← was False, now always clickable
        self.close_btn.setFont(QFont("Arial", 9, QFont.Bold))
        self.close_btn.setStyleSheet("""
            QPushButton {
                background-color: #c62828; color: white;
                border-radius: 4px; padding: 8px 14px; border: none;
            }
            QPushButton:hover { background-color: #b71c1c; }
        """)
        self.close_btn.clicked.connect(self.close)   # funnels into closeEvent below
        btn_row.addWidget(self.close_btn)
        layout.addLayout(btn_row)
        # ── Abort/lifecycle state ──────────────────────────────────────────
        self._abort_requested = False      # user clicked Abort/Close and confirmed
        self._abort_confirmed_pending_close = False
        self._abort_cleanup_done = False   # guards _run_abort_relay_cleanup() idempotency
        self._abort_cleanup_event = Event()
        self._stopping_poll_timer = None
        self._active_operator_popups = []   # NEW — tracked so closeEvent can hide/restore them
        self._abort_decision_pending = False
        self._deferred_popup_requests = []
        self._abort_confirmation_timer = None
        self._abort_confirmation_shown = False
        self._abort_hidden_popups = []
        self._deferred_done_result = None
        # ── Launch worker thread ──────────────────────────────────────────
        _monitor = getattr(parent, '_monitor', None) if parent else None
        self._worker = SelfTestWorker(
            device_name, all_devices, connected_devices, skipped_devices,
            monitor=_monitor
        )
        _diag_mode = "Equipment Self Test / All Devices" if all_devices else f"Equipment Self Test / {device_name}"
        begin_test_run(self, _diag_mode, getattr(_monitor, "registry", None),
                       getattr(getattr(_monitor, "_worker", None), "psu_owner", None))
        crash_event("EQUIPMENT_SELF_TEST_STARTED", screen=self, mode=_diag_mode,
                    registry=getattr(_monitor, "registry", None))
        track_worker(self._worker, label="EquipmentSelfTestWorker", screen=self,
                     mode=_diag_mode, registry=getattr(_monitor, "registry", None))
# after
        _run_generation = self._worker.run_generation
        self._worker.log_signal.connect(self._on_log)
        self._worker.done_signal.connect(
            lambda passed, generation=_run_generation:
                self._on_done_for_generation(generation, passed)
        )
        self._worker.lifecycle_signal.connect(self._on_worker_lifecycle)
        self._worker.operator_signal.connect(self._show_operator_prompt)
        self._worker.operator_yesno_signal.connect(self._show_operator_yesno_prompt)
        self._worker.queue_popup_signal.connect(self._show_queued_popup)
        self._worker.clear_log_signal.connect(self._on_clear_log)
        self._worker.psu_recovery_popup_signal.connect(self._show_psu_recovery_popup)
        self._worker.psu_recovery_abort_signal.connect(self._on_psu_recovery_abort_requested)
        self._worker._psu_abort_signal_connected = True
        self._worker._psu_popup_signal_connected = True
        self._worker._psu_popup_close_ack_required = True
        # Qt's own thread-lifecycle signal — the ONLY thing allowed to
        # tell us the QThread object is safe to stop tracking / let the
        # dialog actually close.
        self._worker.finished.connect(
            lambda generation=_run_generation:
                self._on_worker_finished_for_generation(generation)
        )
        self._worker.start()

    def _on_done_for_generation(self, generation, passed):
        if generation != getattr(self._worker, "run_generation", None):
            return
        self._on_done(passed)

    def _on_worker_finished_for_generation(self, generation):
        if generation != getattr(self._worker, "run_generation", None):
            return
        self._on_worker_qthread_finished()

    @pyqtSlot(str, object)
    def _on_worker_lifecycle(self, state, generation):
        if generation != getattr(self._worker, "run_generation", None):
            return
        if state in (
                SelfTestWorker.LIFECYCLE_COMPLETION_CLEANUP,
                SelfTestWorker.LIFECYCLE_COMPLETION_READY):
            if self._abort_decision_pending:
                self._resume_after_abort_cancelled(
                    getattr(self, "_abort_hidden_popups", [])
                )
                self._abort_hidden_popups = []
            self._show_finalizing_state()
        elif state in (
                SelfTestWorker.LIFECYCLE_ABORT_REQUESTED,
                SelfTestWorker.LIFECYCLE_ABORT_CLEANUP):
            if self._abort_requested:
                self.close_btn.setEnabled(False)
                self.close_btn.setText("Stopping...")

    def _worker_lifecycle_state(self):
        worker = getattr(self, "_worker", None)
        getter = getattr(worker, "lifecycle_state", None)
        if callable(getter):
            try:
                return getter()
            except RuntimeError:
                pass
        return SelfTestWorker.LIFECYCLE_RUNNING

    def _show_finalizing_state(self):
        self._abort_decision_pending = False
        timer = getattr(self, "_abort_confirmation_timer", None)
        if timer is not None:
            timer.stop()
        worker = getattr(self, "_worker", None)
        if worker is not None:
            gate = getattr(worker, "_execution_gate", None)
            if gate is not None:
                gate.set()
        button = getattr(self, "close_btn", None)
        if button is not None:
            button.setEnabled(False)
            button.setText("Finalizing...")

    @pyqtSlot(object)
    def _show_psu_recovery_popup(self, request):
        if self._abort_requested or self.test_completed:
            request.choose_cancel()
            return
        popup = PSURecoveryDialog(request, self)
        self._active_operator_popups.append(popup)
        popup.finished.connect(
            lambda _result, p=popup, r=request: self._psu_recovery_popup_finished(p, r)
        )
        popup.show()
        popup.raise_()
        popup.activateWindow()

    def _psu_recovery_popup_finished(self, popup, request):
        if popup in self._active_operator_popups:
            self._active_operator_popups.remove(popup)
        if popup._closing_for_result:
            request.acknowledge_closed()

    @pyqtSlot()
    def _on_psu_recovery_abort_requested(self):
        try:
            if not self._abort_requested:
                self._deferred_popup_requests.clear()
                self._deferred_done_result = None
                self._begin_cooperative_abort()
        finally:
            self._worker._psu_abort_ack_event.set()

    @pyqtSlot(str, bool)
    def _on_log(self, message: str, is_error: bool):
        upper_message = str(message).upper()
        if ("PSU" in upper_message and any(marker in upper_message for marker in (
                "VI_ERROR", "VISAIOERROR", "VISA I/O ERROR", "VISA TIMEOUT",
                "RESOURCE NOT FOUND", "SESSION OR OBJECT REFERENCE",
                "TRACEBACK", "PYVISA", "INSUFFICIENT LOCATION INFORMATION",
        ))):
            from core.terminal_logging import safe_print
            safe_print(f"[PSU DIAGNOSTIC] {message}", flush=True)
            message = (
                "[PSU] Communication could not be restored. Check PSU power, "
                "USB cable and USBTMC connection; use the recovery dialog to retry or cancel."
            )
            is_error = False
        if any(token in upper_message for token in (
            "DMM READING FAILED (",
            "OSCILLOSCOPE RECONNECTED SUCCESSFULLY.",
            "OSCILLOSCOPE RECOVERY FAILED AFTER BOUNDED RETRIES.",
        )):
            print(f"[DEVICE RECOVERY] {message}", flush=True)
            return
        # Once abort has been requested, the operator only needs the single
        # confirmation line already appended by _begin_cooperative_abort —
        # everything the worker/test-module emits while it winds down
        # (shutdown-tail relay/PSU chatter, listener resume, cleanup
        # housekeeping) is diagnostic noise for the log panel. Send it to
        # the terminal instead so it's still there for debugging.
        if self._abort_requested:
            print(f"[LOG] {message}")
            return
        self._append(message, is_error)
    @pyqtSlot()
    def _on_clear_log(self):
        """
        Wipes the visible log panel right as the device's own test module
        begins. self.log_lines is untouched, so Save Log as PDF and the
        final .log file still contain the full run, pre-step included.
        """
        self.log_box.clear()
    @pyqtSlot(bool)
    def _on_done(self, passed: bool):
        # An aborted run still emits done_signal (TestAbortRequested is
        # caught inside SelfTestWorker.run(), not propagated), so this slot
        # fires even when the operator cancelled. In that case the abort
        # outcome — "ABORTED", no report finalized, no result popup — is
        # owned entirely by _on_worker_qthread_finished (driven by Qt's
        # `finished` signal). Saving a PASS/FAIL report and popping the
        # result dialog here would be wrong: the test never ran to
        # completion, so there's nothing legitimate to finalize.
        state = self._worker_lifecycle_state()
        completion_states = {
            SelfTestWorker.LIFECYCLE_COMPLETION_CLEANUP,
            SelfTestWorker.LIFECYCLE_COMPLETION_READY,
            SelfTestWorker.LIFECYCLE_COMPLETED,
        }
        if self._abort_decision_pending and state not in completion_states:
            self._deferred_done_result = bool(passed)
            return
        if self._abort_decision_pending:
            # The worker crossed into its normal completion path while the
            # Abort confirmation was pending. Resolve the UI pause as a
            # cancellation; do not convert completion into a second cleanup.
            self._resume_after_abort_cancelled(getattr(self, "_abort_hidden_popups", []))
            self._abort_hidden_popups = []
        if self._abort_requested:
            return
        crash_event("EQUIPMENT_SELF_TEST_COMPLETED", screen=self,
                    mode="All Devices" if self.all_devices else self.device_name,
                    result="passed" if passed else "failed")
        
        # ── Override passed flag by scanning log lines for any FAIL ──────────
        # Individual test modules emit "[FAIL]" lines but may not propagate the
        # failure back through the worker's _passed flag. Scanning log_lines is
        # the authoritative source of truth.
        has_fail, has_pass = _scan_verdict(self.log_lines)
        if has_fail:
            passed = False          # at least one sub-test failed → whole report is FAIL
        elif not has_pass and not passed:
            passed = False          # no PASS logged either, honour the worker's verdict
        result = "PASS" if passed else "FAIL"
        self.test_result = result   # expose to caller
        _report_device = "All_Devices" if self.all_devices else _report_name(self.device_name)
        # ── Finalise xlsx + PDF ───────────────────────────────────────────────
        try:
            xlsx_path, pdf_path = finalize_self_test_report(
                _report_device, result, self.log_lines
            )
            self._final_xlsx = xlsx_path
            self._final_pdf  = pdf_path
        except Exception as _e:
            print(f"[SELF-TEST] finalize failed (non-fatal): {_e}")
            self._final_xlsx = None
            self._final_pdf  = None
                # ── Write final log file ──────────────────────────────────────────────
        try:
            from core.paths import LOGS_SELF_TEST_DIR
            safe      = _report_device.replace(" ", "_").replace("(", "").replace(")", "")
            ts        = datetime.now().strftime("%d%m%Y_%H%M")
            final_log = LOGS_SELF_TEST_DIR / f"SELF_TEST_{safe}_{result}_{ts}.log"
            with open(final_log, "w", encoding="utf-8") as f:
                for line in self.log_lines:
                    f.write(line + "\n")
            temp_log = getattr(self, "_st_log_path", None)
            if temp_log:
                from pathlib import Path as _Path
                _tp = _Path(temp_log)
                if _tp.exists() and _tp.resolve() != final_log.resolve():
                    _tp.unlink(missing_ok=True)
            self._final_log_path = str(final_log)
            print(f"[SELF-TEST] Log saved → {final_log}")
        except Exception as _le:
            print(f"[SELF-TEST LOG] write failed (non-fatal): {_le}")
            self._final_log_path = None
        # ── Auto popup with real PASS/FAIL once the report is finalized ──
        try:
            _TestResultPopup(result, parent=self).exec_()
        except Exception as _ce:
            print(f"[SELF-TEST] Result popup failed (non-fatal): {_ce}")
        # ── Only now — after the operator has dismissed the result popup —
        # resume device listeners and the reconnect timer. Doing this
        # earlier (inside the worker's own cleanup, before done_signal was
        # even emitted) is what let a spurious MCU disconnect/reconnect
        # pair sit queued and then flush the instant the popup's exec_()
        # opened its nested event loop, producing the toast flicker.
        # Only now — after the operator has dismissed the result popup —
        # resume device listeners and the reconnect timer.
        try:
            self._worker.resume_after_result_shown()
        except Exception as _re:
            print(f"[SELF-TEST] Listener resume after result popup failed (non-fatal): {_re}")
        # Terminal UI state is published only after worker safety cleanup,
        # report finalization, result handling, and listener handback finish.
        self.test_completed = True
        marker = getattr(self._worker, "mark_ui_completed", None)
        if callable(marker):
            marker(passed=(result == "PASS"))
        self.save_btn.setEnabled(True)
        self.close_btn.setEnabled(True)
        self.close_btn.setText("Close")
    @pyqtSlot(str, str, str)
    def _show_operator_prompt(self, title: str, message: str, image_path: str):
        if self._defer_popup_if_aborting("operator", (title, message, image_path)):
            return
        # ── Ensure this popup starts from a clean, unset state — closes the
        # race where the worker's .wait() (called right after emitting this
        # signal) could see a stale set() from an earlier popup and return
        # before the operator has actually clicked OK.
        self._worker._operator_event.clear()
        self._worker.last_operator_popup_closed = False
        popup = OperatorInfoPopup(
            title=title,
            message=message,
            image_path=image_path if image_path else None,
            buttons="ok",
            parent=self
        )
        self._active_operator_popups.append(popup)   # NEW
        def _cleanup(_):
            if getattr(popup, "operator_response", None) == "CLOSE":
                self._append("Operator clicked Close", True)
            self._worker._operator_event.set()
            if popup in self._active_operator_popups:   # NEW
                self._active_operator_popups.remove(popup)
            QTimer.singleShot(0, self._flush_deferred_popup_requests)
        popup.finished.connect(_cleanup)
        popup.setWindowModality(Qt.NonModal)
        popup.setWindowFlags(popup.windowFlags() | Qt.WindowStaysOnTopHint)
        popup.show()
    @pyqtSlot(str, str, str)
    def _show_operator_yesno_prompt(self, title: str, message: str, image_path: str):
        if self._defer_popup_if_aborting("yesno", (title, message, image_path)):
            return
        self._worker._operator_event.clear()
        self._worker.last_operator_response = None
        self._worker.last_operator_popup_closed = False
        popup = OperatorInfoPopup(
            title=title,
            message=message,
            image_path=image_path if image_path else None,
            buttons="yes_no",
            parent=self
        )
        self._active_operator_popups.append(popup)   # NEW
        def _on_finished(_result_code):
            if popup.operator_response == "CLOSE":
                self._worker.last_operator_response = "NO"
                self._worker.last_operator_popup_closed = True
                self._append("Operator clicked Close", True)
            else:
                self._worker.last_operator_response = popup.operator_response  # "YES" or "NO"
            self._worker._operator_event.set()
            if popup in self._active_operator_popups:   # NEW
                self._active_operator_popups.remove(popup)
            QTimer.singleShot(0, self._flush_deferred_popup_requests)
        popup.finished.connect(_on_finished)
        popup.setWindowModality(Qt.NonModal)
        popup.setWindowFlags(popup.windowFlags() | Qt.WindowStaysOnTopHint)
        popup.show()
    @pyqtSlot(str, str, object, str, object, object)
    def _show_queued_popup(self, title, message, image_path, buttons, extra, callback):
        if self._defer_popup_if_aborting(
                "queued", (title, message, image_path, buttons, extra, callback)):
            return
        popup = OperatorInfoPopup(
            title=title,
            message=message,
            image_path=image_path if image_path else None,
            buttons=buttons,
            parent=self
        )
        self._active_operator_popups.append(popup)   # NEW
        def _remove(_result):
            if popup.operator_response == "CLOSE":
                self._append("Operator clicked Close", True)
                if hasattr(popup, "yes_btn"):
                    popup.operator_response = "NO"
                    self._worker.last_operator_response = "NO"
                    self._worker.last_operator_popup_closed = True
            if popup in self._active_operator_popups:
                self._active_operator_popups.remove(popup)
            QTimer.singleShot(0, self._flush_deferred_popup_requests)
        popup.finished.connect(_remove)   # NEW
        if callback:
            popup.finished.connect(
                lambda result, p=popup, cb=callback: self._complete_queued_popup(cb, result, p)
            )
        popup.setWindowModality(Qt.NonModal)
        popup.setWindowFlags(popup.windowFlags() | Qt.WindowStaysOnTopHint)
        popup.show()

    def _defer_popup_if_aborting(self, kind, args):
        """Queue popup requests in GUI arrival order while Abort is undecided."""
        if self._abort_requested:
            # A signal queued before confirmation may be delivered after the
            # worker starts cleanup. Consume it without reopening its popup.
            return True
        if not self._abort_decision_pending:
            return False
        self._deferred_popup_requests.append((kind, args))
        # This request was emitted by a worker that is now waiting for its
        # popup callback, which is already a safe pause point.
        self._worker._pause_ack_event.set()
        return True

    def _complete_queued_popup(self, callback, result, popup):
        if self._abort_requested:
            return
        callback(result, popup)

    def _dispatch_popup_request(self, kind, args):
        if self._abort_requested:
            return
        if kind == "operator":
            self._show_operator_prompt(*args)
        elif kind == "yesno":
            self._show_operator_yesno_prompt(*args)
        else:
            self._show_queued_popup(*args)

    def _resume_after_abort_cancelled(self, hidden_popups):
        """Resume exactly once, then restore existing and queued prompts."""
        if self._abort_requested or not self._abort_decision_pending:
            return
        self._abort_decision_pending = False
        self._worker._execution_gate.set()
        self._worker._pause_ack_event.clear()
        for popup in hidden_popups:
            try:
                popup.show()
                popup.raise_()
                popup.activateWindow()
            except RuntimeError:
                pass
        self._flush_deferred_popup_requests()

    def _flush_deferred_popup_requests(self):
        if (self._abort_requested or self._abort_decision_pending
                or self._active_operator_popups or not self._deferred_popup_requests):
            if (not self._abort_requested and not self._abort_decision_pending
                    and not self._active_operator_popups
                    and not self._deferred_popup_requests
                    and self._deferred_done_result is not None):
                passed, self._deferred_done_result = self._deferred_done_result, None
                QTimer.singleShot(0, lambda result=passed: self._on_done(result))
            return
        kind, args = self._deferred_popup_requests.pop(0)
        self._dispatch_popup_request(kind, args)
    # ── Same rich colorizer as SingleTestScreen ──────────────────────────
    def _parse_log_line(self, message: str):
        import re
        OFF_BLACK  = "#cccccc"
        PASS_GREEN = "#4caf50"
        FAIL_RED   = "#ef5350"
        YELLOW     = "#fbc02d"
        CYAN       = "#89dceb"
        upper = message.upper()
        is_pass_line = "PASS" in upper or "✅" in upper or "✓" in upper or "SUCCESS" in upper or "SUCCESSFULLY" in upper
        is_fail_line = "FAIL" in upper or "❌" in upper or "✗" in upper
        # Section separator
        if message.startswith("==========") and message.endswith("=========="):
            return [(message, YELLOW)]
        # SKIP lines
        if "[SKIP]" in message:
            return [(message, CYAN)]
        UNIT_PATTERN = re.compile(
            r'(?<![a-zA-Z])'
            r'(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*'
            r'(Vrms|mVrms|uVrms|µVrms|dBrA|dBu|dBm|dB|mV|kΩ|GΩ|MΩ|Ω|ohm|kHz|MHz|Hz|ms|µs|us|mA|mW|rpm|°C|°F|%|V|A|s|W)'
            r'(?=\s|,|;|\.|$|\)|\]|%)',
            re.IGNORECASE
        )
        OL_PATTERN = re.compile(r'\bOL\b', re.IGNORECASE)
        clean = re.sub(r'\s*(✓\s*PASS|✗\s*FAIL|PASS|FAIL)\s*$', '', message, flags=re.IGNORECASE).rstrip()
        value_color = PASS_GREEN if is_pass_line else (FAIL_RED if is_fail_line else OFF_BLACK)
        matches = sorted(
            [(m, "unit") for m in UNIT_PATTERN.finditer(clean)] +
            [(m, "ol")   for m in OL_PATTERN.finditer(clean)],
            key=lambda x: x[0].start()
        )
        parts = []
        last = 0
        for m, _ in matches:
            if m.start() > last:
                parts.append((clean[last:m.start()], OFF_BLACK))
            parts.append((m.group(0), value_color))
            last = m.end()
        if last < len(clean):
            parts.append((clean[last:], OFF_BLACK))
        already_has_pass = "✓" in message or "✅" in message
        already_has_fail = "✗" in message or "❌" in message
        if is_pass_line and not already_has_pass:
            parts.append((" ✓ PASS", PASS_GREEN))
        elif is_fail_line and not already_has_fail:
            parts.append((" ✗ FAIL", FAIL_RED))
        return parts if parts else [(message, OFF_BLACK)]
    def _append(self, text: str, is_error: bool = False):
        import re
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}]  {text}"
        self.log_lines.append(line)
        # Write to live log file
        if getattr(self, "_st_log_path", None):
            append_self_test_log(self._st_log_path, line)
        cursor = self.log_box.textCursor()
        cursor.movePosition(cursor.End)
        def insert(txt, color):
            fmt = self.log_box.currentCharFormat()
            fmt.setForeground(QColor(color))
            cursor.insertText(txt, fmt)
        # Timestamp in dim gray
        insert(f"[{ts}] ", "#666666")
        if is_error:
            insert(text + "\n", "#ef5350")
        else:
            parts = self._parse_log_line(text)
            for part_text, color in parts:
                insert(part_text, color)
            insert("\n", "#cccccc")
        self.log_box.setTextCursor(cursor)
        self.log_box.ensureCursorVisible()
    def _update_stopping_line(self, text: str):
        """
        Rewrite a single 'Stopping...' line in place, with a fresh
        timestamp, instead of appending a new line every tick. Only used
        by the cooperative-abort poll timer. Not written to the on-disk
        log file (it's a transient UI status, not a distinct event) —
        the final "Worker stopped safely" outcome is still recorded via
        the normal print/log paths once abort actually completes.
        """
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}]  {text}"
        doc = self.log_box.document()
        cursor = self.log_box.textCursor()
        if self._stopping_line_block is None:
            cursor.movePosition(cursor.End)
            if not doc.isEmpty():
                cursor.insertBlock()
            self._stopping_line_block = cursor.blockNumber()
        else:
            block = doc.findBlockByNumber(self._stopping_line_block)
            cursor.setPosition(block.position())
            cursor.movePosition(cursor.EndOfBlock, cursor.KeepAnchor)
            cursor.removeSelectedText()
        fmt = cursor.charFormat()
        fmt.setForeground(QColor("#fbc02d"))
        cursor.setCharFormat(fmt)
        cursor.insertText(line)
        self.log_box.setTextCursor(cursor)
        self.log_box.ensureCursorVisible()
    def _save_pdf(self):
        """
        Convert the finalized .log/.txt log file (already written by
        append_self_test_log during the run) into a colorized PDF, saved
        into LOGS_PDF_DIR. Falls back to colorizing self.log_lines directly
        if the on-disk log file is missing for any reason.
        """
        from core.paths import LOGS_PDF_DIR
        final_log_path = getattr(self, "_final_log_path", None)
        if final_log_path and Path(final_log_path).exists():
            with open(final_log_path, "r", encoding="utf-8") as f:
                lines_to_render = [ln.rstrip("\n") for ln in f.readlines()]
        else:
            lines_to_render = self.log_lines
        _report_device = "All_Devices" if self.all_devices else _report_name(self.device_name)
        safe_name = _report_device.replace(" ", "_").replace("(", "").replace(")", "")
        result    = "FAIL" if _scan_verdict(lines_to_render)[0] else "PASS"
        date_part = datetime.now().strftime("%d%m%Y")
        time_part = datetime.now().strftime("%H%M")
        pdf_path  = LOGS_PDF_DIR / f"SELF_TEST_{safe_name}_{result}_{date_part}_{time_part}_LOG.pdf"
        c = rl_canvas.Canvas(str(pdf_path), pagesize=A4)
        w, h = A4
        c.setFillColor(colors.HexColor("#ffffff"))
        c.rect(0, 0, w, h, fill=1, stroke=0)
        c.setFont("Helvetica-Bold", 14)
        c.setFillColor(colors.HexColor("#1a5da8"))
        c.drawString(40, h - 50, f"Self Test Log – {_report_device}")
        c.setFont("Helvetica", 9)
        c.setFillColor(colors.HexColor("#444444"))
        c.drawString(40, h - 68, f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        y = h - 100
        # ── Unicode → ASCII so Courier font renders cleanly ───────────────
        _UNICODE_MAP = {
            "µ": "u", "✓": "[OK]", "✅": "[OK]", "✗": "[FAIL]",
            "❌": "[FAIL]", "⚠": "[WARN]", "°": " deg",
            "\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"',
            "Ω": "ohm", "—": "-", "–": "-", "•": "-",
            "─": "-", "━": "-", "│": "|", "→": "->", "➜": "->", "●": "*",
        }
        def _ascii_safe(s: str) -> str:
            for u, a in _UNICODE_MAP.items():
                s = s.replace(u, a)
            # Catch anything still non-latin1 and drop it cleanly instead of "?"
            return "".join(c if ord(c) < 256 else "" for c in s)
        c.setFont("Courier", 9)
        for line in lines_to_render:
            safe_line  = _ascii_safe(line)
            upper_line = safe_line.upper()
            if "FAIL" in upper_line:
                color = colors.HexColor("#c62828")
            elif "PASS" in upper_line or "[OK]" in upper_line or "SUCCESS" in upper_line:
                color = colors.HexColor("#2e7d32")
            elif "[SKIP]" in upper_line:
                color = colors.HexColor("#0277bd")
            elif safe_line.strip().startswith("==========") and safe_line.strip().endswith("=========="):
                color = colors.HexColor("#e65100")
            else:
                color = colors.HexColor("#333333")
            c.setFillColor(color)
            # Word-aware wrapping at 90 chars (safe for A4 + Courier 9)
            max_chars = 90
            words     = safe_line.split(" ")
            current   = ""
            for word in words:
                test = (current + " " + word).lstrip() if current else word
                if len(test) > max_chars:
                    if y < 50:
                        c.showPage()
                        c.setFillColor(colors.HexColor("#ffffff"))
                        c.rect(0, 0, w, h, fill=1, stroke=0)
                        y = h - 40
                        c.setFont("Courier", 9)
                        c.setFillColor(color)
                    c.drawString(40, y, current)
                    y -= 14
                    current = word
                else:
                    current = test
            if current:
                if y < 50:
                    c.showPage()
                    c.setFillColor(colors.HexColor("#ffffff"))
                    c.rect(0, 0, w, h, fill=1, stroke=0)
                    y = h - 40
                    c.setFont("Courier", 9)
                    c.setFillColor(color)
                c.drawString(40, y, current)
                y -= 14
        c.save()
        _LogSavedPopup(pdf_path.name, parent=self).exec_()
    def closeEvent(self, event):
        # Once the worker QThread has genuinely finished (test_completed True
        # via _on_done, or via _on_worker_qthread_finished after an abort),
        # closing is always safe — allow it through.
        if self.test_completed:
            event.accept()
            self.done(QDialog.Accepted if self.test_result != "ABORTED" else QDialog.Rejected)
            return
        lifecycle = self._worker_lifecycle_state()
        if lifecycle in (
                SelfTestWorker.LIFECYCLE_COMPLETION_CLEANUP,
                SelfTestWorker.LIFECYCLE_COMPLETION_READY,
                SelfTestWorker.LIFECYCLE_COMPLETED):
            event.ignore()
            self._show_finalizing_state()
            return
        if lifecycle in (
                SelfTestWorker.LIFECYCLE_ABORT_REQUESTED,
                SelfTestWorker.LIFECYCLE_ABORT_CLEANUP,
                SelfTestWorker.LIFECYCLE_ABORT_STOPPED):
            event.ignore()
            return
        # Still running: never close/destroy the dialog (and never let the
        # QThread reference be dropped) while isRunning() is True.
        event.ignore()
        if self._abort_requested:
            # Abort already in progress — user clicked Close/X again while
            # "Stopping..." — just remind them, don't stack up confirmations.
            return
        if self._abort_decision_pending:
            # The first Abort confirmation owns the pause; a second close event
            # must not create another decision dialog or resume the worker.
            return
        # NEW — hide any operator popup currently on screen instead of
        # letting it stack with the abort confirmation.
        self._abort_decision_pending = True
        self._abort_confirmation_shown = False
        self._worker._execution_gate.clear()
        self._worker._pause_ack_event.clear()
        self._abort_hidden_popups = [p for p in self._active_operator_popups if p.isVisible()]
        for p in self._abort_hidden_popups:
            p.hide()
        if self._abort_hidden_popups:
            # An operator popup is only displayed after its worker has emitted
            # the request and is waiting for the operator's response.
            self._worker._pause_ack_event.set()
        self._abort_confirmation_timer = QTimer(self)
        self._abort_confirmation_timer.setInterval(20)
        self._abort_confirmation_timer.timeout.connect(self._poll_abort_pause_acknowledgement)
        self._abort_confirmation_timer.start()

    def _poll_abort_pause_acknowledgement(self):
        if not self._abort_decision_pending or self._abort_requested:
            if self._abort_confirmation_timer is not None:
                self._abort_confirmation_timer.stop()
            return
        if (self._worker._pause_ack_event.is_set()
                and not self._abort_confirmation_shown):
            self._abort_confirmation_timer.stop()
            self._abort_confirmation_shown = True
            self._show_abort_confirmation()

    def _show_abort_confirmation(self):
        if not self._abort_decision_pending or self._abort_requested:
            return
        confirm_box = QMessageBox(self)
        confirm_box.setWindowTitle("Abort Self Test")
        confirm_box.setIcon(QMessageBox.Question)
        confirm_box.setText(
            "The self test is still running.\n\n"
            "Aborting will request the running step to stop at its next "
            "safe checkpoint. Hardware will be left in a safe state "
            "automatically once it stops.\n\n"
            "Are you sure you want to abort?"
        )
        confirm_box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        confirm_box.setDefaultButton(QMessageBox.No)
        confirm_box.setWindowFlags(confirm_box.windowFlags() | Qt.WindowStaysOnTopHint)
        confirm_box.raise_()
        confirm_box.activateWindow()
        reply = confirm_box.exec_()
        if reply != QMessageBox.Yes:
            self._resume_after_abort_cancelled(self._abort_hidden_popups)
            self._abort_hidden_popups = []
            return
        # Keep execution gated permanently on confirmed Abort. Do not dispatch
        # deferred requests or run their callbacks during cleanup.
        self._deferred_popup_requests.clear()
        self._deferred_done_result = None
        if not self._begin_cooperative_abort():
            self._resume_after_abort_cancelled(self._abort_hidden_popups)
            self._abort_hidden_popups = []
            self._show_finalizing_state()
            return
        # on Yes close any popup that was hidden for the confirmation box.
        for p in self._abort_hidden_popups:
            try:
                p.close()
            except RuntimeError:
                pass
        self._abort_hidden_popups = []
    def _begin_cooperative_abort(self):
        """
        Requests cancellation and puts the dialog into a non-closable
        'Stopping...' state. Ownership of the QThread object is NEVER
        released here — only _on_worker_qthread_finished (driven by Qt's
        own `finished` signal) may transition us out of this state.
        """
        if self._abort_requested:
            return False
        request_abort = getattr(self._worker, "request_abort", None)
        if callable(request_abort) and not request_abort():
            self._show_finalizing_state()
            return False
        self._abort_requested = True
        self._abort_decision_pending = False
        if self._abort_confirmation_timer is not None:
            self._abort_confirmation_timer.stop()
        self._append("[ABORT] Operator requested test abort.", True)
        print("[THREAD] SelfTestWorker ABORT REQUESTED (dialog)")
        try:
            self._worker.abort_event.set()
            self._worker._execution_gate.clear()
            self._worker._operator_event.set()   # release any operator-popup wait immediately
            self._worker.last_operator_response = "NO"
        except Exception:
            self._worker.abort_event.set()
            self._worker._execution_gate.clear()
            self._worker._operator_event.set()
        self.close_btn.setEnabled(False)
        self.close_btn.setText("Stopping...")
        self.close_btn.setStyleSheet("""
            QPushButton {
                background-color: #757575; color: white;
                border-radius: 4px; padding: 8px 14px; border: none;
            }
        """)
        # Keep the dialog itself on top and focused once abort is
        # confirmed — an operator popup released by _operator_event.set()
        # below may still be visually on screen for a moment, and the
        # dialog showing "Stopping..." should not get buried under it.
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)
        self.show()   # re-applying window flags requires re-showing the widget
        self.raise_()
        self.activateWindow()
        # Non-blocking diagnostic poll — GUI stays responsive. This is a
        # visibility aid only; actual completion is driven by the
        # `finished` signal connected in __init__, never by this timer.
        # Rewrites a single line in place each tick instead of appending a
        # new one, so the log panel shows one live "Still waiting..." line
        # with a running elapsed-time count rather than a growing list.
        self._stopping_poll_timer = QTimer(self)
        self._stopping_poll_timer.setInterval(2000)
        self._elapsed_stopping = 0
        self._stopping_line_block = None   # QTextBlock this line lives in, once created
        def _poll():
            self._elapsed_stopping += 2
            if self._worker.isRunning():
                self._update_stopping_line(
                    f"[ABORT] Still waiting for worker to stop safely... ({self._elapsed_stopping}s)"
                )
            else:
                self._stopping_poll_timer.stop()
        self._stopping_poll_timer.timeout.connect(_poll)
        self._stopping_poll_timer.start()
        return True
        
    
    @pyqtSlot()
    def _on_worker_qthread_finished(self):
        """
        Connected to QThread.finished — Qt's own authoritative signal that
        the underlying OS thread has actually exited. This is the ONLY
        place allowed to treat the worker as safely stopped after an
        abort. If the worker finished normally (not via abort),
        _on_done() has already run via done_signal (which is emitted just
        before the thread function returns, so it always arrives first).
        """
        print("[THREAD] SelfTestWorker FINISHED")
        crash_event("EQUIPMENT_SELF_TEST_WORKER_EXITED", screen=self,
                    mode="All Devices" if self.all_devices else self.device_name,
                    result="aborted" if self._abort_requested else self.test_result)
        if self._abort_decision_pending:
            # Thread exit is itself a completed safe pause acknowledgement.
            self._worker._pause_ack_event.set()
        if self._stopping_poll_timer is not None:
            self._stopping_poll_timer.stop()
        if not self._abort_requested:
            end_test_run(self, self.test_result)
            return   # normal completion path — _on_done already handled everything
        # SELF-TEST ABORT SAFETY: the test worker has fully stopped (Qt
        # `finished`), so nothing is still issuing relay commands. Now OFF
        # every relay registered for this test, with a real progress bar.
        self._run_abort_relay_cleanup()
        marker = getattr(self._worker, "mark_ui_aborted", None)
        if callable(marker):
            marker()
        if getattr(self._worker, "_psu_recovery_cancelled", False):
            off_results = getattr(self._worker, "_abort_psu_off_results", {})
            failed = [f"CH{channel}" for channel in (1, 2)
                      if not off_results.get(channel, False)]
            if failed:
                QMessageBox.warning(
                    self, "PSU Outputs Need Manual Check",
                    "Communication could not be restored, so OFF state could not be "
                    f"verified for {', '.join(failed)}. Check CH1 and CH2 on the PSU "
                    "front panel and switch them OFF if needed. CH3 was not changed.",
                )
        self.test_completed = True
        self.test_result = "ABORTED"
        end_test_run(self, "ABORTED")
        self.save_btn.setEnabled(True)
        self.close_btn.setEnabled(True)
        self.close_btn.setText("Close")
        # Stays the same red as the original "Abort Test" button — an
        # aborted run's Close button shouldn't look identical to a normal
        # completion's, since it's confirming a cancelled run, not success.
        self.close_btn.setStyleSheet("""
            QPushButton {
                background-color: #c62828; color: white;
                border-radius: 4px; padding: 8px 14px; border: none;
            }
            QPushButton:hover { background-color: #b71c1c; }
        """)
        # NEW — replace the last "Still waiting..." line with the real
        # result instead of leaving the log looking stuck at (Ns).
        self._update_stopping_line("[ABORT] Worker stopped safely — you can close this dialog.")
        print("[ABORT] Worker stopped safely — you can now close this dialog.")
        
    def _run_abort_relay_cleanup(self):
        """Run the confirmed-abort relay cleanup once and signal its completion."""
        if self._abort_cleanup_done:
            self._abort_cleanup_event.set()
            return
        self._abort_cleanup_done = True
        try:
            from core.self_test_relay_manager import (
                relays_for_device, AbortRelayCleanupDialog,
            )
            worker = self._worker
            current = getattr(worker, "_current_device_name", None)
            if current is None:
                current = worker.device_name if not worker.all_devices else None
            relays = relays_for_device(current) if current else []
            if not relays:
                self._resume_listeners_after_abort()
                return
            dialog = AbortRelayCleanupDialog(
                relays, parent=self, finalize=self._resume_listeners_after_abort,
            )
            dialog.exec_()
            if dialog.failed:
                parent_screen = self.parent()
                if (parent_screen is not None
                        and getattr(parent_screen, "_equipment_test_active", False)):
                    parent_screen._deferred_self_test_cleanup_errors.append(
                        "Abort relay cleanup could not turn OFF: "
                        + ", ".join(dialog.failed)
                    )
                    print(
                        "[DEVICE RECOVERY] Abort relay cleanup incomplete; "
                        "details will be shown after the self-test dialog closes", flush=True,
                    )
                self._append(
                    "[ABORT] Ran into a problem turning all channels off. "
                    "Failed relay(s): " + ", ".join(dialog.failed), True)
            else:
                self._append("[ABORT] All registered relays switched OFF.", False)
        finally:
            self._abort_cleanup_event.set()
    def _resume_listeners_after_abort(self):
        """Resume listeners and shut down APx after abort hardware cleanup."""
        cleanup_ok = True
        self._worker._equipment_apx_cleanup_started = True
        monitor = getattr(self._worker, "_monitor", None)
        run_all_resumed = False
        if monitor is not None:
            if (getattr(self._worker, "all_devices", False)
                    and hasattr(monitor, "resume_after_self_test")):
                try:
                    self._worker._sync_registry_sessions()
                    if monitor.resume_after_self_test() is False:
                        cleanup_ok = False
                except Exception as exc:
                    cleanup_ok = False
                    print(f"[ABORT] Device Monitor resume failed: {exc}")
                try:
                    import core.dmm_reader as dmm_module
                    dmm_module.unbind_run_all_session()
                except Exception as exc:
                    cleanup_ok = False
                    print(f"[ABORT] DMM Run All session cleanup failed: {exc}")
                print("[ABORT] Device Monitor sessions resumed")
                run_all_resumed = True
            if not run_all_resumed:
                for listener in getattr(monitor, "_listeners", []):
                    try:
                        listener.resume()
                    except Exception:
                        cleanup_ok = False
                try:
                    monitor._reconnect_timer.start()
                except Exception:
                    cleanup_ok = False
                try:
                    monitor.resume_mcu_ui_signals()
                except Exception:
                    cleanup_ok = False
                print("[ABORT] Device listeners resumed")
        try:
            from devices.apx_analyzer import APX_IO_LOCK, get_apx_api
            apx = get_apx_api()
            if apx is not None:
                with APX_IO_LOCK:
                    apx.BenchMode.Generator.On = False
                    try:
                        apx.AudibleSignalMonitor.Enabled = False
                    except Exception:
                        pass
                print("[ABORT] APX generator turned OFF")
        except Exception as exc:
            print(f"[ABORT] APX generator shutdown skipped (non-fatal): {exc}")
            cleanup_ok = False
        return cleanup_ok


class DisconnectToast(QWidget):
    """
    Non-blocking, non-modal disconnect/reconnect notification.
    Appears in the top-right of the parent window, auto-dismisses after 6 s,
    or when the user clicks the X button. Never touches the main thread event loop.
    """
    def __init__(self, title: str, body: str, parent=None, severity: str = "error"):
        super().__init__(parent, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setAttribute(Qt.WA_ShowWithoutActivating)   # ← KEY: never steals focus
        accent = "#d32f2f" if severity == "error" else "#2e7d32"   # NEW
        icon = "⚠" if severity == "error" else "✓"                 # NEW
        self.setFixedWidth(320)
        self.setStyleSheet(f"""
            QWidget {{
                background-color: #1e1e2e;
                border: 1px solid {accent};
                border-radius: 8px;
            }}
            QLabel {{ border: none; background: transparent; }}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(4)
        # Title row
        title_row = QHBoxLayout()
        icon_lbl = QLabel(icon)
        icon_lbl.setStyleSheet(f"color:{accent}; font-size:14px;")
        title_lbl = QLabel(title)
        title_lbl.setFont(QFont("Arial", 9, QFont.Bold))
        title_lbl.setStyleSheet(f"color:{accent};")
        close_btn = QPushButton("✕")
        close_btn.setFixedSize(20, 20)
        close_btn.setStyleSheet("""
            QPushButton {
                background: transparent; color: #585b70;
                border: none; font-size: 11px;
            }
            QPushButton:hover { color: #cdd6f4; }
        """)
        close_btn.clicked.connect(self.close)
        title_row.addWidget(icon_lbl)
        title_row.addWidget(title_lbl, 1)
        title_row.addWidget(close_btn)
        layout.addLayout(title_row)
        body_lbl = QLabel(body)
        body_lbl.setWordWrap(True)
        body_lbl.setStyleSheet("color:#cdd6f4; font-size:8pt;")
        layout.addWidget(body_lbl)
        self.adjustSize()
        # Position: top-right of parent
        if parent:
            pr = parent.geometry()
            x = pr.right() - self.width() - 16
            y = pr.top() + 80
            self.move(x, y)
        # Auto-dismiss after 6 s
        QTimer.singleShot(6000, self.close)
    def mousePressEvent(self, event):
        self.close()
