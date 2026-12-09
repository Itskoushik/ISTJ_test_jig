import traceback
import re
import threading
from pathlib import Path
from dialogs.calibration_popup import CalibrationPopup
from dialogs.test_completion_dialog import TestCompletionModal, export_test_report_pdf
from dialogs.abort_test_dialog import AbortTestConfirmationPopup
from dialogs.relay_default_dialog import install_default_state_popup
from dialogs.disconnect_result_dialog import DisconnectResultDialog
from dialogs.OperatorInfoPopup import OperatorInfoPopup
from dialogs.logs_viewer_dialog import LogsViewerDialog
from threading import Event
from core.logger import Logger
from core.log_rendering import parse_log_line, validate_log_patterns
from core.paths import RESOURCES_DIR,TEST_LOGS_DIR,SESSION_FILE,PDF_TEST_REPORTS_DIR
from db.db_paths import TEST_REPORT_OUTPUT_DIR
from core.stm32_commands import STM32RelayController
from core.excel_logger import create_model_report,finalize_report,write_excel,get_report_test_result,rename_report,discard_active_report
from core.apx_recovery import install_apx_recovery_hooks, remove_apx_recovery_hooks
from core.relay_hooks import install_relay_hooks, remove_relay_hooks
from devices.apx_analyzer import (
    generator_control, read_generator_state, get_apx,
    configure_apx, configure_apx_jb, set_generator_scale_factor, close_apx,
)
from datetime import datetime as dt
import time
from datetime import datetime
from PyQt5.QtGui import *
from PyQt5.QtCore import *
from PyQt5.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QTextEdit, QComboBox, QDialog,
    QScrollArea, QSizePolicy, QGridLayout, QFrame, QMessageBox, QApplication
)
import pyvisa
from threading import Lock
from psu.psu_threads import VoltageMonitorThread
from psu.psu_commands import PSUCommands
from tests import (
    microphone_audio,
    phones_audio,
    mic_limiter,
    vos_delay,
    voltage_measurement,
    resistance_measurement,
    transient,
    lighting_test,
    box_init,
    jb_seq
)
from core.stm32_commands import STM32RelayController
from core.relay_state_tracker import RelayStateTracker
from core.tuning_workflow import remove_tuning_hooks
from core.inspection_pause import InspectionAwareEvent, InspectionPauseMixin
from psu.psu_transactions import (
    PSUChannelShutdownResult, run_psu_transaction, get_psu_recovery_lock,
    run_screen_psu_command,
)
from core.worker_coordination import wait_for_worker, acquire_reconnect_lock
from core.test_abort import TestAbortRequested
from core.navigation import is_live_widget, navigate_screen
from core.crash_diagnostics import event as crash_event, begin_test_run, end_test_run, track_worker
from core.startup_failure_cleanup import show_startup_failure_dialog
from core.ui_icons import load_ui_icon, set_labeled_button_icon


def _worker_diagnostic(screen, message: str):
    """Write internal worker detail to the terminal, never the Running Logs UI."""
    print(f"[WORKER] {message}")


def _psu_terminal_log(message: str):
    """Write concise PSU operation status to the terminal only."""
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {message}")

class PSUAutomationThread(QThread):
    def __init__(self, screen):
        super().__init__()
        self.screen = screen

    def run(self):
        _worker_diagnostic(self.screen, "PSU automation worker started")
        try:
            self.screen.run_psu_automation()
        finally:
            _worker_diagnostic(self.screen, "PSU automation worker finished")


class InitializationThread(QThread):
    failed = pyqtSignal(str)

    def __init__(self, screen):
        super().__init__()
        self.screen = screen

    def run(self):
        _worker_diagnostic(self.screen, "Initialization worker started")
        try:
            self.screen.run_initialization()
        except Exception as exc:
            details = traceback.format_exc()
            _worker_diagnostic(self.screen, f"Initialization worker failed: {details}")
            if "TEST_ABORTED_BY_USER" not in str(exc) and not self.screen.abort_event.is_set():
                self.failed.emit(f"{type(exc).__name__}: {exc}")
        finally:
            _worker_diagnostic(self.screen, "Initialization worker finished")


class StartupPreparationThread(QThread):
    """Perform discovery and readiness checks without blocking the GUI."""
    prepared = pyqtSignal(bool, str)

    def __init__(self, screen):
        super().__init__()
        self.screen = screen

    def run(self):
        _worker_diagnostic(self.screen, "Startup preparation worker started")
        try:
            ok, message = self.screen._prepare_startup_hardware()
        except Exception as exc:
            _worker_diagnostic(self.screen, traceback.format_exc())
            ok, message = False, f"Startup preparation failed: {type(exc).__name__}: {exc}"
        _worker_diagnostic(self.screen, f"Startup preparation worker finished: success={ok}")
        self.prepared.emit(ok, message)


class AbortWorkerThread(QThread):
    abort_done = pyqtSignal()          # must NOT shadow QThread.finished

    def __init__(self, screen, reset_relays: bool, user_abort_sequence=False,
                 preserve_report=False):
        super().__init__()
        self.screen = screen
        self.reset_relays = reset_relays
        self.user_abort_sequence = user_abort_sequence
        self.preserve_report = preserve_report
        self.error = None

    def run(self):
        try:
            self.screen.abort_test_internal(
                self.reset_relays, user_abort_sequence=self.user_abort_sequence,
                preserve_report=self.preserve_report,
            )
        except Exception as exc:
            self.error = str(exc)
            _worker_diagnostic(self.screen, f"Abort cleanup failed: {type(exc).__name__}: {exc}")
        finally:
            self.abort_done.emit()


class DisconnectCleanupThread(QThread):
    finished_result = pyqtSignal(bool, str)

    def __init__(self, screen, all_channels=False):
        super().__init__()
        self.screen = screen
        self.all_channels = all_channels
        self.quiescence_failed = False

    def run(self):
        screen = self.screen
        try:
            completion = getattr(screen, "_completion_cleanup_thread", None)
            completion_was_running = completion is not None and completion.isRunning()
            if completion_was_running:
                wait_for_worker(completion, "completion cleanup before disconnect")
            init = getattr(screen, "init_thread", None)
            wait_for_worker(init, "initialization worker before disconnect")
            psu = getattr(screen, "psu_thread", None)
            wait_for_worker(psu, "test worker before disconnect")
            screen.stop_voltage_monitoring(wait_for_exit=True)
            reconnect_lock = getattr(screen, "_reconnect_lock", None)
            acquire_reconnect_lock(reconnect_lock, "PSU reconnect before disconnect")
            if not completion_was_running and getattr(screen, "test_running", False):
                screen.abort_test_internal(reset_relays=False)
            if self.all_channels:
                shutdown = screen._safe_shutdown_all_psu_channels(context="disconnect")
                ok = bool(shutdown)
                error = getattr(shutdown, "diagnostic", "")
            else:
                ok = screen._safe_shutdown_test_channels(context="device disconnect")
                error = "PSU shutdown could not be verified"
            self.finished_result.emit(bool(ok), "" if ok else (error or "PSU shutdown could not be verified"))
        except Exception as exc:
            self.quiescence_failed = isinstance(exc, TimeoutError)
            _worker_diagnostic(screen, traceback.format_exc())
            detail = str(exc) if self.quiescence_failed else "Disconnect cleanup failed. See terminal diagnostics."
            self.finished_result.emit(False, detail)


class AbortWaitThread(QThread):
    """Wait off the GUI thread until the active test workers have unwound."""
    workers_stopped = pyqtSignal(bool, str)

    def __init__(self, screen):
        super().__init__()
        self.screen = screen
        self.result = (False, "Abort coordinator did not finish.")
        self.finished.connect(self._emit_result)

    def _emit_result(self):
        self.workers_stopped.emit(*self.result)

    def run(self):
        try:
            self._run_coordinator()
        except TimeoutError as exc:
            _worker_diagnostic(self.screen, f"Abort cleanup remains pending: {exc}")
            try:
                from devices.apx_analyzer import report_apx_call_unresponsive
                worker = (getattr(self.screen, "psu_thread", None)
                          or getattr(self.screen, "init_thread", None))
                report_apx_call_unresponsive(
                    self.screen, type(worker).__name__ if worker is not None else "unknown",
                )
            except Exception as diagnostic_exc:
                _worker_diagnostic(
                    self.screen,
                    f"Could not inspect active APx call during abort wait: {diagnostic_exc}",
                )
            self.result = (False, str(exc))
        except Exception as exc:
            _worker_diagnostic(self.screen, f"Abort coordinator failed: {type(exc).__name__}: {exc}")
            self.result = (False, str(exc))

    def _run_coordinator(self):
        disconnect = getattr(self.screen, "_disconnect_cleanup_thread", None)
        if disconnect is not None and disconnect is not QThread.currentThread() and disconnect.isRunning():
            wait_for_worker(disconnect, "disconnect cleanup")
        completion = getattr(self.screen, "_completion_cleanup_thread", None)
        if completion is not None and completion is not QThread.currentThread() and completion.isRunning():
            wait_for_worker(completion, "normal completion cleanup")
        # Initialization may still be about to create the PSU worker. Wait for
        # it first, then read the final worker reference to avoid missing it.
        worker = getattr(self.screen, "init_thread", None)
        if worker is not None and worker is not QThread.currentThread() and worker.isRunning():
            wait_for_worker(worker, "initialization worker")
        worker = getattr(self.screen, "psu_thread", None)
        if worker is not None and worker is not QThread.currentThread() and worker.isRunning():
            wait_for_worker(worker, "test worker")
        try:
            self.screen.stop_voltage_monitoring(wait_for_exit=True)
        except Exception as exc:
            self.result = (False, f"Could not stop voltage monitoring: {exc}")
            return
        reconnect_lock = getattr(self.screen, "_reconnect_lock", None)
        # Do not clean up hardware while a reconnect daemon can issue VISA commands.
        acquire_reconnect_lock(reconnect_lock, "PSU reconnect")
        self.result = (True, "")


class CompletionCleanupThread(QThread):
    """Wait for test workers, then shut down CH1/CH2 and reset relays off-GUI."""
    cleanup_done = pyqtSignal(bool, str)

    def __init__(self, screen):
        super().__init__()
        self.screen = screen
        self.result = None

    def run(self):
        screen = self.screen
        try:
            for worker in (screen.init_thread, screen.psu_thread):
                wait_for_worker(worker, "test worker before completion cleanup")
            screen.stop_voltage_monitoring(wait_for_exit=True)
            reconnect_lock = getattr(screen, "_reconnect_lock", None)
            acquire_reconnect_lock(reconnect_lock, "PSU reconnect before completion cleanup")
            psu_ok = screen._abort_shutdown_psu_ch1_ch2(
                "normal test completion", command_off=True, verify_output=False
            )
            apx_ok = _turn_off_apx_generator_for_cleanup(screen, "normal test completion")
            relay_ok = False
            if psu_ok and apx_ok:
                relay_ok = _reset_relays_with_diagnostics(screen, "normal test completion")
            else:
                _worker_diagnostic(screen,
                    "Relay reset skipped because PSU CH1/CH2 OFF command write or APx generator "
                    "OFF verification failed; relay reset preconditions failed")
            _worker_diagnostic(screen, "Remaining PSU finalization started")
            try:
                screen.unfreeze_psu_front_panel()
                screen.psu_send_command("*CLS")
                screen.psu_send_command("SYST:LOC")
                _worker_diagnostic(screen, "Remaining PSU finalization completed")
            except Exception as exc:
                _worker_diagnostic(screen, f"PSU finalization failed: {type(exc).__name__}: {exc}")
            if not psu_ok or not apx_ok or not relay_ok:
                self.result = (False, "PSU CH1/CH2 OFF command, APx generator OFF, or relay reset failed")
            else:
                self.result = (True, "")
        except Exception as exc:
            _worker_diagnostic(screen, traceback.format_exc())
            self.result = (False, "Completion cleanup failed. See terminal diagnostics.")
        finally:
            if self.result is None:
                self.result = (False, "Completion cleanup ended without a result")
            self.cleanup_done.emit(*self.result)


def _reset_relays_with_diagnostics(screen, stage: str) -> bool:
    """Run the default-state sweep and report its controller acknowledgement."""
    _worker_diagnostic(screen, f"Relay reset starting default-state sweep ({stage})")
    abort_event = getattr(screen, "abort_event", None)
    abort_was_set = abort_event is not None and abort_event.is_set()
    if abort_was_set:
        _worker_diagnostic(screen, "Test workers stopped; allowing final relay sweep despite abort")
        abort_event.clear()
    try:
        result = STM32RelayController.send_with_retry(
            STM32RelayController.set_default_states
        )
    except Exception as exc:
        _worker_diagnostic(screen, f"Relay reset failed during {stage}; {type(exc).__name__}: {exc}; acknowledgements NOT verified")
        return False
    finally:
        if abort_was_set:
            abort_event.set()

    verified = result is True
    _worker_diagnostic(screen,
        f"Relay reset {'successful' if verified else 'failed'} during {stage}; "
        f"send_with_retry={result!r}; acknowledgements {'verified' if verified else 'NOT verified'}"
        f"{'' if verified else '; detail: ' + getattr(STM32RelayController, '_last_default_state_error', 'unknown relay error')}")
    if not verified:
        screen.log_signal.emit(f"Relay reset failed during {stage}.", True)
    return verified


def _turn_off_apx_generator_for_cleanup(screen, stage: str) -> bool:
    """Send APx generator OFF on the existing session and verify its state."""
    try:
        if get_apx() is None:
            raise RuntimeError("APx session is unavailable")
        generation = getattr(screen, "_test_generation", 0)
        if "abort" in str(stage).lower():
            _worker_diagnostic(screen, f"[ABORT] event=APX_CLEANUP_STARTED generation={generation}")
        command_result = generator_control(screen, state="off")
        if command_result is not True:
            raise RuntimeError(f"APx generator OFF command was not accepted: {command_result!r}")
        verify_off = "abort" in str(stage).lower()
        readback = read_generator_state() if verify_off else "not requested by existing stage policy"
        ok = (readback is False) if verify_off else True
        _worker_diagnostic(screen,
            f"APx generator OFF {'verified' if ok else 'NOT verified'} ({stage}; "
            f"command_return={command_result!r}; readback={readback!r})")
        if ok and "abort" in str(stage).lower():
            _worker_diagnostic(screen, f"[ABORT] event=APX_GENERATOR_OFF_VERIFIED generation={generation}")
        if not ok:
            screen.log_signal.emit("APx generator OFF could not be verified.", True)
        return ok
    except Exception as exc:
        _worker_diagnostic(screen, f"APx generator OFF raised {type(exc).__name__}: {exc} ({stage})")
        screen.log_signal.emit("APx generator OFF command failed.", True)
        return False


class ExitFinalizeThread(QThread):
    finished_result = pyqtSignal(str, bool, str)

    def __init__(self, screen, action):
        super().__init__()
        self.screen = screen
        self.action = action
        self.result = (action, False, "Exit finalizer did not finish.")

    def run(self):
        try:
            if not self.screen._safe_shutdown_test_channels(
                    context=f"{self.action} final verification"):
                self.result = (self.action, False, "PSU CH1/CH2 shutdown could not be verified.")
                self.finished_result.emit(*self.result)
                return
            if self.action == "close":
                app = QApplication.instance()
                if app is not None and hasattr(app, "_trigger_psu_shutdown"):
                    app._trigger_psu_shutdown(existing_psu=self.screen.psu_inst)
                else:
                    close_apx()
            else:
                if self.screen.psu_inst:
                    with self.screen.psu_lock:
                        self.screen.psu_inst.close()
                    self.screen.psu_inst = None
                if getattr(self.screen, "osc_conn", None):
                    from devices.oscilloscope_connection import release_test_oscilloscope
                    release_test_oscilloscope(self.screen)
                self.rm = None
                if STM32RelayController._active_screen is self.screen:
                    STM32RelayController._active_screen = None
            self.result = (self.action, True, "")
            self.finished_result.emit(*self.result)
        except Exception as exc:
            _worker_diagnostic(self.screen, traceback.format_exc())
            self.result = (self.action, False, "Exit cleanup failed. See terminal diagnostics.")
            self.finished_result.emit(*self.result)


class AbortReportThread(QThread):
    report_done = pyqtSignal(object, object)

    def __init__(self, screen, model_short, is_jbox, serial):
        super().__init__()
        self.screen = screen
        self.model_short = model_short
        self.is_jbox = is_jbox
        self.serial = serial

    def run(self):
        try:
            pdf_path = self.screen._save_aborted_report(
                self.model_short, self.is_jbox, self.serial,
            )
            self.report_done.emit(pdf_path, None)
        except Exception as exc:
            self.report_done.emit(None, str(exc))
# ============================================================================
# SCREEN 4: FULL TEST SCREEN (MODIFIED HEADER WITH BACK BUTTON)
# ============================================================================
_ORPHAN_THREADS = []   # a QThread that refuses to stop is parked here, never destroyed while running


def _navigate_back_after_terminal_abort(screen):
    """Navigate away while the existing abort cleanup keeps running."""
    if getattr(screen, "_terminal_back_navigation_emitted", False):
        return
    screen._terminal_back_navigation_emitted = True
    screen._back_navigation_after_abort = False
    previous_screen = getattr(screen, "previous_screen", None)
    app = QApplication.instance()
    if is_live_widget(previous_screen):
        screen.return_to_test_selection.emit()
        if (getattr(app, "current_screen", None) is screen
                or not previous_screen.isVisible()):
            navigate_screen(screen, previous_screen)
    else:
        show_selection = getattr(app, "show_test_selection", None)
        if callable(show_selection):
            show_selection(source_screen=screen)

class FullTestScreen(InspectionPauseMixin, QMainWindow):
    """
    Main test execution screen with PSU automation, configuration management,
    and live voltage/current monitoring.
    """
    test_completed = pyqtSignal()
    return_to_test_selection = pyqtSignal()
    return_to_connection = pyqtSignal()
    log_signal = pyqtSignal(str, bool) 
    show_popup_signal = pyqtSignal([str, str, object, str, object],
                               [str, str, object, str, object, bool],
                               [str, str, object, str, object, bool, int])
    update_popup_signal = pyqtSignal(str)
    completion_signal = pyqtSignal()
    _trigger_queue_signal = pyqtSignal()
    ui_reset_after_abort_signal = pyqtSignal()
    voltage_label_refresh_signal = pyqtSignal() 
    _inspection_ready_signal = pyqtSignal()
    _psu_disconnect_toast_signal = pyqtSignal()
    _psu_reconnect_failed_signal = pyqtSignal()
    _dbra_popup_request_signal = pyqtSignal(str, str, object, object)
    _dmm_abort_requested_signal = pyqtSignal()




    
    def __init__(self, psu_owner=None, instrument_registry=None):
        super().__init__()
        crash_event("SCREEN_CREATED", screen=self, screen_kind="FullTestScreen",
                    registry=instrument_registry, owner=psu_owner)
        self.destroyed.connect(lambda _obj=None, name="FullTestScreen", sid=hex(id(self)):
                               crash_event("SCREEN_DESTROYED", screen_kind=name, screen_id=sid))
        validate_log_patterns()
        self._init_inspection_pause()
        self.show_popup_signal[str, str, object, str, object, bool, int].connect(
            self.show_operator_popup_rich_sized
        )

        self.show_popup_signal[str, str, object, str, object, bool].connect(
            self.show_operator_popup
        )

        self.show_popup_signal[str, str, object, str, object].connect(
            self.show_operator_popup
        )

        self._trigger_queue_signal.connect(self._process_popup_queue)
        self.update_popup_signal.connect(self.update_active_popup)
        self.ui_reset_after_abort_signal.connect(self._reset_ui_after_abort)
        self.voltage_label_refresh_signal.connect(self._update_voltage_label_gui)
        self._psu_disconnect_toast_signal.connect(self._show_psu_disconnect_toast)
        self._psu_reconnect_failed_signal.connect(self._show_psu_failed_dialog)
        self._dbra_popup_request_signal.connect(self._show_dbra_monitor_popup)
        self._dmm_abort_requested_signal.connect(self.abort_test)
        # ================= SESSION READ =================
        try:
            with open(SESSION_FILE, "r") as f:
                lines = f.readlines()

                self.session_name = lines[0].strip()
                self.session_id = lines[1].strip()
                self.session_role = lines[2].strip()

        except Exception:
            self.session_name = "Unknown"
            self.session_id = "Unknown"
            self.session_role = "Unknown"
        self.psu_owner = psu_owner
        self.instrument_registry = instrument_registry
        self.psu_lock = getattr(psu_owner, "psu_lock", None) or Lock()
        self.voltage_monitor_thread = None
        self.voltage_stop_event = Event()
        self._psu_shutdown_lock = Lock()
        self._psu_shutdown_in_progress = False
        self._reconnect_generation = 0

        self.operator_event = InspectionAwareEvent(self._inspection_checkpoint_from_wait)
        self._reconnect_event = Event() 
        self._abort_pending_event = Event()     # NEW
        self._abort_pending_event.set()         # NEW
        self._awaiting_reconnect_ack = False
        self.overall_test_passed = True
        self.logs_history = [] # To store (timestamp, message, is_error)
        self._abort_ui_logs_cleared = False
        self._disconnect_in_progress = False
        self._disconnect_done = False          # ← ADD THIS (missing in full_test)
        self._psu_error_handled = False        # ← ADD THIS (missing in full_test)
        self._reconnect_in_progress = False
        self._psu_reconnect_thread = None
        self._psu_reconnect_start_lock = threading.Lock()
        self._reconnect_lock = Lock()   # ADD THIS# ← ADD THIS (missing in full_test)
        self._psu_ready_event = Event()
        self._psu_ready_event.set()
        # Relay popup readiness is separate: Retry must not release a waiter
        # until PSU reconnect has completed ISTJ recovery and relay restore.
        self._relay_ready_event = Event()
        self._relay_ready_event.set()
        self._ch1_output_enabled = False
        self._ch1_intent_version = 0
        self._relay_recovery_pending_current_command = False
        self._relay_recovery_resume_pending = False
        self._relay_recovery_snapshot_required = False
        self._pending_ch1_restore_after_relay = False
        self._pending_ch1_intent_version = None
        self._popup_queue = []
        self._popup_queue_lock = Lock()
        self._popup_busy = False
        self.abort_event = Event()   # ✅ For immediate termination request
        self._abort_source = None
        self.psu_thread = None       # ✅ Track the running automation thread
        self.init_thread = None


        self.setWindowTitle("HAL - Full Test")
        self.setWindowIcon(QIcon(str(RESOURCES_DIR / "istj.png")))
        self.setMinimumSize(QSize(1000, 750))
        self.setStyleSheet("background-color: #f5f5f5;")
        self.showMaximized()
        self.log_signal.connect(self.append_log)
        self.completion_signal.connect(self.show_test_completion)
        self.logger = Logger(TEST_LOGS_DIR / f"test_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log")
        self.test_running = False
        self._test_lifecycle_active = False
        self._test_generation = 0
        self.voltage_value = 0.0
        self.current_value = 0.0
        self.config_locked = False
        
        # PSU automation state
        self.psu_port = None
        self.current_channel = None
        self.voltage_monitor_thread = None
        
        self.psu_inst = getattr(psu_owner, "psu_inst", None)
        self.rm = (getattr(psu_owner, "resource_managers", {}).get("psu")
                   if psu_owner is not None else pyvisa.ResourceManager())
        self.osc_conn = None

        self.channel_ocp_limits = {}
        self._ocp_tripped_channels = set()
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(20, 16, 20, 16)
        main_layout.setSpacing(16)
        

        # =====================================================================
        # TOP HEADER BAR – Clean gradient-like appearance
        # =====================================================================
        top_bar = QFrame()
        top_bar.setStyleSheet("""
            QFrame {
                background-color: #ffffff;
                border-bottom: 1px solid #e0e0e0;
                border-radius: 0px;
            }
        """)
        top_bar.setFixedHeight(60)
        
        top_layout = QHBoxLayout(top_bar)
        top_layout.setContentsMargins(16, 8, 16, 8)
        top_layout.setSpacing(16)
        
        # Logo + Title on the left
        logo_label = QLabel()
        logo_pixmap = QPixmap(str(RESOURCES_DIR / "hal_logo.png"))
        if logo_pixmap.isNull():
            logo_pixmap = QPixmap(100, 50)
            logo_pixmap.fill(QColor("#1a5da8"))
        else:
            logo_pixmap = logo_pixmap.scaledToWidth(100, Qt.SmoothTransformation)
        logo_label.setPixmap(logo_pixmap)
        logo_label.setAlignment(Qt.AlignCenter)
        logo_label.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        top_layout.addWidget(logo_label, 0, Qt.AlignLeft | Qt.AlignVCenter)

        title_label = QLabel("HAL – Full Test")
        title_label.setFont(QFont("Arial", 14, QFont.Bold))
        title_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        title_label.setStyleSheet("color: #1a1a1a; background-color: transparent; border: none; padding: 0px;")
        top_layout.addWidget(title_label, 0, Qt.AlignLeft | Qt.AlignVCenter)

        top_layout.addStretch()

        # Back button (NEW) – positioned before Power Supply label
        self.back_btn = QPushButton("Back")
        self.back_btn.setMinimumHeight(40)
        self.back_btn.setMinimumWidth(120)
        self.back_btn.setMaximumWidth(120)
        self.back_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.back_btn.setFont(QFont("Arial", 9, QFont.Bold))
        self.back_btn.setIconSize(QSize(18, 18))
        self.back_btn.setFocusPolicy(Qt.NoFocus)
        set_labeled_button_icon(self.back_btn, "back.svg", "Back")
        self.back_btn.setText("Back ")
        self.back_btn.setStyleSheet("""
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
        self.back_btn.clicked.connect(self.on_back_clicked)
        top_layout.addWidget(self.back_btn, 0, Qt.AlignRight | Qt.AlignVCenter)
        
        # Power Supply info in center-right (after Back button)
        self.voltage_label = QLabel("Power Supply: 0.0 V | 0.0 A")
        self.voltage_label.setFont(QFont("Arial", 11, QFont.Bold))
        self.voltage_label.setAlignment(Qt.AlignCenter)
        self.voltage_label.setStyleSheet("""
            QLabel {
                color: #1a5da8;
                padding: 6px 12px;
                background-color: #f0f4f8;
                border-radius: 4px;
            }
        """)
        self.voltage_label.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        top_layout.addWidget(self.voltage_label, 0, Qt.AlignRight | Qt.AlignVCenter)

        # Disconnect button on the right
        disconnect_btn = QPushButton()
        disconnect_btn.setMinimumHeight(40)
        disconnect_btn.setMinimumWidth(165)
        disconnect_btn.setMaximumWidth(160)
        disconnect_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        disconnect_btn.setFont(QFont("Arial", 9, QFont.Bold))
        disconnect_btn.setIconSize(QSize(18, 18))
        disconnect_btn.setFocusPolicy(Qt.NoFocus)
        disconnect_icon = QPixmap(str(RESOURCES_DIR / "disconnect.png"))
        if not disconnect_icon.isNull():
            disconnect_btn.setIcon(QIcon(disconnect_icon))
        disconnect_btn.setText("DISCONNECT")
        disconnect_btn.setStyleSheet("""
            QPushButton {
                background-color: #d32f2f;
                color: white;
                border: none;
                border-radius: 4px;
                padding: 8px 12px;
                font-weight: bold;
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
        
        main_layout.addWidget(top_bar, 0)

        # =====================================================================
        # MAIN SCROLLABLE CONTENT AREA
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
        scroll_layout.setSpacing(16)

        # ==========================================================
        # CONTROL PANEL CONTAINER – Professional styled frame
        # ==========================================================
        control_panel_frame = QFrame()
        control_panel_frame.setStyleSheet("""
            QFrame {
                background-color: #ffffff;
                border: 1px solid #e0e0e0;
                border-radius: 6px;
            }
        """)
        control_panel_frame.setFrameShape(QFrame.StyledPanel)
        control_panel_layout = QVBoxLayout(control_panel_frame)
        control_panel_layout.setContentsMargins(0, 0, 0, 0)
        control_panel_layout.setSpacing(0)

        # Control Panel Header Bar (Blue strip)
        header_bar = QFrame()
        header_bar.setStyleSheet("""
            QFrame {
                background-color: #1a5da8;
                border-radius: 6px 6px 0px 0px;
            }
        """)
        header_bar.setFixedHeight(44)
        header_layout = QHBoxLayout(header_bar)
        header_layout.setContentsMargins(16, 0, 16, 0)
        header_layout.setSpacing(0)

        header_label = QLabel("Control Panel")
        header_label.setFont(QFont("Arial", 11, QFont.Bold))
        header_label.setStyleSheet("color: #ffffff; letter-spacing: 0.3px; background-color: transparent; border: none; padding: 0px;")
        header_layout.addWidget(header_label)
        header_layout.addStretch()

        control_panel_layout.addWidget(header_bar)

        # Configuration grid inside the frame
        config_container = QWidget()
        config_container.setStyleSheet("background-color: #ffffff;")
        config_grid = QGridLayout(config_container)
        config_grid.setContentsMargins(24, 20, 24, 20)
        config_grid.setHorizontalSpacing(48)
        config_grid.setVerticalSpacing(16)

        # ==========================================
        # LEFT SECTION: ALHx Configuration
        # ==========================================
        
        # ALHx Model Label (plain text, no background)
        alhx_model_label = QLabel("Station Box:")
        alhx_model_label.setFont(QFont("Arial", 9, QFont.Bold))
        alhx_model_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        alhx_model_label.setMinimumWidth(120)
        alhx_model_label.setStyleSheet("color: #374151; background-color: transparent; border: none; padding: 0px; margin: 0px;")

        self.alhx_combo = QComboBox()
        self.alhx_combo.addItems(["N200 - ALH1", "N200 - ALH2", "N200 - ALH3"])
        self.alhx_combo.setMinimumHeight(32)
        self.alhx_combo.setFont(QFont("Arial", 9))
        self.alhx_combo.setStyleSheet("""
            QComboBox {
                border: 1px solid #d0d0d0;
                border-radius: 3px;
                padding: 5px 8px;
                background-color: #ffffff;
                color: #333;
            }
            QComboBox:focus {
                border: 1px solid #1a5da8;
                background-color: #fafbfc;
            }
            QComboBox::drop-down {
                border: none;
            }
            QComboBox:disabled {
                background-color: #e8e8e8;
                border: 1px solid #d0d0d0;
                color: #999999;
            }
        """)

        config_grid.addWidget(alhx_model_label, 0, 0, Qt.AlignRight | Qt.AlignVCenter)
        config_grid.addWidget(self.alhx_combo, 0, 1, Qt.AlignLeft | Qt.AlignVCenter)

        # ALHx Serial Number Label (plain text, no background)
        alhx_sn_label = QLabel("STBX Serial Number:")
        alhx_sn_label.setFont(QFont("Arial", 9, QFont.Bold))
        alhx_sn_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        alhx_sn_label.setMinimumWidth(120)
        alhx_sn_label.setStyleSheet("color: #374151; background-color: transparent; border: none; padding: 0px; margin: 0px;")

        self.alhx_serial = QLineEdit()
        self.alhx_serial.setPlaceholderText("SN-XXXXXXX")
        self.alhx_serial.setMinimumHeight(32)
        self.alhx_serial.setFont(QFont("Arial", 9))
        self.alhx_serial.setStyleSheet("""
            QLineEdit {
                border: 1px solid #d0d0d0;
                border-radius: 3px;
                padding: 5px 8px;
                background-color: #ffffff;
                color: #333;
            }
            QLineEdit:focus {
                border: 1px solid #1a5da8;
                background-color: #fafbfc;
            }
            QLineEdit:disabled {
                background-color: #e8e8e8;
                border: 1px solid #d0d0d0;
                color: #999999;
            }
        """)
        self.alhx_serial.setValidator(QRegExpValidator(QRegExp("[A-Za-z0-9]*")))
        self.alhx_serial.editingFinished.connect(
            lambda: self.alhx_serial.setText(self.alhx_serial.text().upper())
        )
        self.alhx_serial.returnPressed.connect(lambda: self.mod_combo.setFocus())

        config_grid.addWidget(alhx_sn_label, 1, 0, Qt.AlignRight | Qt.AlignVCenter)
        config_grid.addWidget(self.alhx_serial, 1, 1, Qt.AlignLeft | Qt.AlignVCenter)

        # Select Module (ALHx) Label (plain text, no background)
        mod_alhx_label = QLabel("Select MOD:")
        mod_alhx_label.setFont(QFont("Arial", 9, QFont.Bold))
        mod_alhx_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        mod_alhx_label.setMinimumWidth(120)
        mod_alhx_label.setStyleSheet("color: #374151; background-color: transparent; border: none; padding: 0px; margin: 0px;")

        self.mod_combo = QLineEdit()
        self.mod_combo.setPlaceholderText("e.g. 02")
        self.mod_combo.setMinimumHeight(32)
        self.mod_combo.setMaxLength(2)
        self.mod_combo.setFont(QFont("Arial", 9))
        self.mod_combo.setValidator(QRegExpValidator(QRegExp("[0-9]{0,2}")))
        self.mod_combo.editingFinished.connect(
            lambda: self.mod_combo.setText(self.mod_combo.text().strip().zfill(2) if self.mod_combo.text().strip() else "")
        )
        self.mod_combo.returnPressed.connect(self._focus_after_mod_combo)
        self.mod_combo.setStyleSheet("""
            QLineEdit {
                border: 1px solid #d0d0d0;
                border-radius: 3px;
                padding: 5px 8px;
                background-color: #ffffff;
                color: #333;
            }
            QLineEdit:focus {
                border: 1px solid #1a5da8;
                background-color: #fafbfc;
            }
            QLineEdit:disabled {
                background-color: #e8e8e8;
                border: 1px solid #d0d0d0;
                color: #999999;
            }
        """)

        config_grid.addWidget(mod_alhx_label, 2, 0, Qt.AlignRight | Qt.AlignVCenter)
        config_grid.addWidget(self.mod_combo, 2, 1, Qt.AlignLeft | Qt.AlignVCenter)

        # ==========================================
        # RIGHT SECTION: Junction Box Configuration
        # ==========================================

        # Junction Box Label (plain text, no background)
        jbox_label = QLabel("Junction Box:")
        jbox_label.setFont(QFont("Arial", 9, QFont.Bold))
        jbox_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        jbox_label.setMinimumWidth(120)
        jbox_label.setStyleSheet("color: #374151; background-color: transparent; border: none; padding: 0px; margin: 0px;")

        self.jbox_combo = QComboBox()
        self.jbox_combo.addItems(["No Junction Box", "N200 - ALH4"])
        self.jbox_combo.setMinimumHeight(32)
        self.jbox_combo.setFont(QFont("Arial", 9))
        self.jbox_combo.setStyleSheet("""
            QComboBox {
                border: 1px solid #d0d0d0;
                border-radius: 3px;
                padding: 5px 8px;
                background-color: #ffffff;
                color: #333;
            }
            QComboBox:focus {
                border: 1px solid #1a5da8;
                background-color: #fafbfc;
            }
            QComboBox::drop-down {
                border: none;
            }
            QComboBox:disabled {
                background-color: #e8e8e8;
                border: 1px solid #d0d0d0;
                color: #999999;
            }
        """)
        self.jbox_combo.currentTextChanged.connect(self.on_jbox_selection_changed)

        config_grid.addWidget(jbox_label, 0, 2, Qt.AlignRight | Qt.AlignVCenter)
        config_grid.addWidget(self.jbox_combo, 0, 3, Qt.AlignLeft | Qt.AlignVCenter)

        # Junction Box Serial Number Label (plain text, no background)
        jbox_sn_label = QLabel("JNBX Serial Number:")
        jbox_sn_label.setFont(QFont("Arial", 9, QFont.Bold))
        jbox_sn_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        jbox_sn_label.setMinimumWidth(120)
        jbox_sn_label.setStyleSheet("color: #374151; background-color: transparent; border: none; padding: 0px; margin: 0px;")

        self.jbox_serial = QLineEdit()
        self.jbox_serial.setPlaceholderText("SN-XXXXXXX")
        self.jbox_serial.setMinimumHeight(32)
        self.jbox_serial.setFont(QFont("Arial", 9))
        self.jbox_serial.setStyleSheet("""
            QLineEdit {
                border: 1px solid #d0d0d0;
                border-radius: 3px;
                padding: 5px 8px;
                background-color: #ffffff;
                color: #333;
            }
            QLineEdit:focus {
                border: 1px solid #1a5da8;
                background-color: #fafbfc;
            }
            QLineEdit:disabled {
                background-color: #e8e8e8;
                border: 1px solid #d0d0d0;
                color: #999999;
            }
        """)
        self.jbox_serial.setValidator(QRegExpValidator(QRegExp("[A-Za-z0-9]*")))
        self.jbox_serial.editingFinished.connect(
            lambda: self.jbox_serial.setText(self.jbox_serial.text().upper())
        )
        self.jbox_serial.returnPressed.connect(lambda: self.mod_jbox_combo.setFocus())
        config_grid.addWidget(jbox_sn_label, 1, 2, Qt.AlignRight | Qt.AlignVCenter)
        config_grid.addWidget(self.jbox_serial, 1, 3, Qt.AlignLeft | Qt.AlignVCenter)

        # Select Module (Junction Box) Label (plain text, no background)
        mod_jbox_label = QLabel("Select MOD:")
        mod_jbox_label.setFont(QFont("Arial", 9, QFont.Bold))
        mod_jbox_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        mod_jbox_label.setMinimumWidth(120)
        mod_jbox_label.setStyleSheet("color: #374151; background-color: transparent; border: none; padding: 0px; margin: 0px;")

        self.mod_jbox_combo = QLineEdit()
        self.mod_jbox_combo.setPlaceholderText("e.g. 01")
        self.mod_jbox_combo.setMinimumHeight(32)
        self.mod_jbox_combo.setFont(QFont("Arial", 9))
        self.mod_jbox_combo.setMaxLength(2)
        self.mod_jbox_combo.setValidator(QRegExpValidator(QRegExp("[0-9]{0,2}")))
        self.mod_jbox_combo.editingFinished.connect(
            lambda: self.mod_jbox_combo.setText(self.mod_jbox_combo.text().strip().zfill(2) if self.mod_jbox_combo.text().strip() else "")
        )
        self.mod_jbox_combo.returnPressed.connect(lambda: self.lock_btn.setFocus())
        self.mod_jbox_combo.setStyleSheet("""
            QLineEdit {
                border: 1px solid #d0d0d0;
                border-radius: 3px;
                padding: 5px 8px;
                background-color: #ffffff;
                color: #333;
            }
            QLineEdit:focus {
                border: 1px solid #1a5da8;
                background-color: #fafbfc;
            }
            QLineEdit:disabled {
                background-color: #e8e8e8;
                border: 1px solid #d0d0d0;
                color: #999999;
            }
        """)

        config_grid.addWidget(mod_jbox_label, 2, 2, Qt.AlignRight | Qt.AlignVCenter)
        config_grid.addWidget(self.mod_jbox_combo, 2, 3, Qt.AlignLeft | Qt.AlignVCenter)

        # Set column stretches for balanced layout
        config_grid.setColumnStretch(0, 0)
        config_grid.setColumnStretch(1, 0)
        config_grid.setColumnStretch(2, 0)
        config_grid.setColumnStretch(3, 0)

        control_panel_layout.addWidget(config_container)

        scroll_layout.addWidget(control_panel_frame)

        # ==========================================================
        # LOCK BUTTON – Centered below Control Panel
        # ==========================================================
        lock_btn_layout = QHBoxLayout()
        lock_btn_layout.setContentsMargins(0, 0, 0, 0)
        lock_btn_layout.addStretch()

        self.lock_btn = QPushButton("Lock On")
        self.lock_btn.setIcon(load_ui_icon("unlock.svg"))
        self.lock_btn.setProperty("uiIconAsset", "unlock.svg")
        self.lock_btn.setIconSize(QSize(18, 18))
        self.lock_btn.setFixedSize(200, 40)
        self.lock_btn.setFont(QFont("Arial", 10, QFont.Bold))
        self.lock_btn.setFocusPolicy(Qt.NoFocus)
        self.lock_btn.setStyleSheet("""
            QPushButton {
                background-color: #1a5da8;
                color: #ffffff;
                border: none;
                border-radius: 4px;
                padding: 8px 12px;
                font-weight: bold;
                letter-spacing: 0.3px;
            }
            QPushButton:hover {
                background-color: #154a8a;
            }
            QPushButton:pressed {
                background-color: #0f3860;
            }
        """)
        self.lock_btn.clicked.connect(self.toggle_lock_configuration)

        lock_btn_layout.addWidget(self.lock_btn)
        lock_btn_layout.addStretch()

        scroll_layout.addLayout(lock_btn_layout)

        # ==========================================================
        # ACTION BUTTONS ROW – Four equal buttons with icons
        # ==========================================================
        action_layout = QHBoxLayout()
        action_layout.setContentsMargins(0, 0, 0, 0)
        action_layout.setSpacing(12)

        self.start_btn = QPushButton("Start Test")
        set_labeled_button_icon(self.start_btn, "start.svg", "Start Test")
        self.start_btn.setMinimumHeight(44)
        self.start_btn.setFont(QFont("Arial", 10, QFont.Bold))
        self.start_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.start_btn.setFocusPolicy(Qt.NoFocus)
        self.start_btn.setStyleSheet("""
            QPushButton:disabled {
                background-color: #9e9e9e;
                color: #e0e0e0;
            }
            QPushButton {
                background-color: #2e7d32;
                color: white;
                border: none;
                border-radius: 4px;
                padding: 8px 12px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #1b5e20;
            }
            QPushButton:pressed {
                background-color: #0d3f1f;
            }
        """)
        self.start_btn.clicked.connect(self.start_test)
        action_layout.addWidget(self.start_btn)

        self.abort_btn = QPushButton("Abort Test")
        self.abort_btn.setMinimumHeight(44)
        self.abort_btn.setFont(QFont("Arial", 10, QFont.Bold))
        self.abort_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.abort_btn.setIconSize(QSize(18, 18))
        self.abort_btn.setFocusPolicy(Qt.NoFocus)
        set_labeled_button_icon(self.abort_btn, "abort.svg", "Abort Test")
        self.abort_btn.setText("Abort Test")
        self.abort_btn.setStyleSheet("""
            QPushButton {
                background-color: #d32f2f;
                color: white;
                border: none;
                border-radius: 4px;
                padding: 8px 12px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #b71c1c;
            }
            QPushButton:pressed {
                background-color: #a71a1a;
            }
        """)
        self.abort_btn.clicked.connect(self.abort_test)
        action_layout.addWidget(self.abort_btn)

        view_logs_btn = QPushButton("View Logs")
        set_labeled_button_icon(view_logs_btn, "logs.svg", "View Logs")
        view_logs_btn.setMinimumHeight(44)
        view_logs_btn.setFont(QFont("Arial", 10, QFont.Bold))
        view_logs_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        view_logs_btn.setFocusPolicy(Qt.NoFocus)
        view_logs_btn.setStyleSheet("""
            QPushButton {
                background-color: #1976d2;
                color: white;
                border: none;
                border-radius: 4px;
                padding: 8px 12px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #1565c0;
            }
            QPushButton:pressed {
                background-color: #1054b8;
            }
        """)
        action_layout.addWidget(view_logs_btn)
        view_logs_btn.clicked.connect(self.open_logs_window)
        for toolbar_button in (self.start_btn, self.abort_btn, view_logs_btn):
            toolbar_button.setFixedHeight(44)
            toolbar_button.setMinimumWidth(0)
            toolbar_button.setIconSize(QSize(18, 18))
            toolbar_button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        for index in range(action_layout.count()):
            action_layout.setStretch(index, 1)
        scroll_layout.addLayout(action_layout)

        # ==========================================================
        # TESTING CONTROLS / RUNNING LOGS SECTION
        # ==========================================================
        logs_container_frame = QFrame()
        logs_container_frame.setStyleSheet("""
            QFrame {
                background-color: #ffffff;
                border: 1px solid #e0e0e0;
                border-radius: 6px;
            }
        """)
        logs_container_layout = QVBoxLayout(logs_container_frame)
        logs_container_layout.setContentsMargins(16, 14, 16, 14)
        logs_container_layout.setSpacing(8)

        logs_title = QLabel("Running Logs:")
        logs_title.setFont(QFont("Arial", 10, QFont.Bold))
        logs_title.setStyleSheet("""
            QLabel {
                color: #374151;
                font-weight: 600;
                letter-spacing: 0.2px;
                background-color: transparent;
                border: none;
                padding: 0px;
            }
        """)
        logs_container_layout.addWidget(logs_title, 0)

        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setMinimumHeight(240)
        self.log_text.setFont(QFont("Courier", 9))
        self.log_text.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.log_text.setStyleSheet("""
            QTextEdit {
                border: 1px solid #2a2a2a;
                background-color: #1a1a1a;
                color: #cccccc;
                border-radius: 4px;
                padding: 8px;
            }
        """)
        logs_container_layout.addWidget(self.log_text, 1)

        scroll_layout.addWidget(logs_container_frame)

        scroll_area.setWidget(scroll_widget)
        main_layout.addWidget(scroll_area, 1)


        # Initialize junction box dependent state
        self.on_jbox_selection_changed(self.jbox_combo.currentText())


    def is_junction_box_mode(self) -> bool:
        station = self.alhx_combo.currentText().strip().upper()
        jbox = self.jbox_combo.currentText().strip().upper()
        return station in ["N200 - ALH1", "N200 - ALH2", "N200 - ALH3"] and jbox == "N200 - ALH4"

    def _focus_after_mod_combo(self):
        """Enter in mod_combo → jump into Junction Box fields if enabled, else the lock button."""
        if self.jbox_serial.isEnabled():
            self.jbox_serial.setFocus()
        else:
            self.lock_btn.setFocus()

    def open_logs_window(self):
        self.request_log_inspection()

    def validate_control_panel(self) -> bool:
        """
        Validate all required fields in the control panel before test start.
        
        Checks:
        - ALHx Model selected
        - ALHx Serial Number filled
        - ALHx Module selected
        - Junction Box fields filled (if applicable)
        - Configuration is locked
        
        Returns:
            True if validation passes, False otherwise.
        """
        # Check ALHx Model
        if not self.alhx_combo.currentText():
            self.show_validation_error("ALHx Model must be selected")
            return False
        
        # Check ALHx Serial Number
        if not self.alhx_serial.text().strip():
            self.show_validation_error("ALHx Serial Number must be filled")
            return False
        
        # Check ALHx MOD
        if not self.mod_combo.text().strip():
            self.show_validation_error("ALHx Module (MOD) must be Filled")
            return False
        if int(self.mod_combo.text().strip()) == 0:
            self.show_validation_error("ALHx Module (MOD) cannot be 00")
            return False
        
        # Check Junction Box dependent fields
        jbox_selection = self.jbox_combo.currentText()
        if jbox_selection != "No Junction Box":
            # Junction Box is selected - validate dependent fields
            if not self.jbox_serial.text().strip():
                self.show_validation_error("Junction Box Serial Number must be filled")
                return False
            
            if not self.mod_jbox_combo.text().strip():
                self.show_validation_error("Junction Box Module (MOD) must be filled")
                return False
            if int(self.mod_jbox_combo.text().strip()) == 0:
                self.show_validation_error("Junction Box Module (MOD) cannot be 00")
                return False
        
        # Check if configuration is locked
        if not self.config_locked:
            self.show_validation_error("Configuration must be LOCKED before starting the test")
            return False
        
        return True

    def start_voltage_monitoring(self):
        if self.voltage_monitor_thread is not None:
            if self.voltage_monitor_thread.isRunning():
                return                           # already running, don't double-start
            self.voltage_monitor_thread = None   # dead thread, clean up
  
        if self.voltage_stop_event.is_set():
            self.voltage_stop_event.clear()# ← MUST clear BEFORE creating thread
        if self._disconnect_in_progress or self.abort_event.is_set():
            return
        self.voltage_monitor_thread = VoltageMonitorThread(
        psu_send_command=self.psu_send_command,
        stop_event=self.voltage_stop_event,
        channel=self.current_channel or 1,
        psu_transaction=self._psu_transaction,
    )
        track_worker(self.voltage_monitor_thread, label="FullTestVoltageMonitor", screen=self,
                     registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))
        self.voltage_monitor_thread.voltage_signal.connect(self.on_voltage_update)
        self.voltage_monitor_thread.start()
        print("[WORKER] Voltage monitor started")


    # AFTER (fixed — wait for thread to actually finish before releasing):
    def stop_voltage_monitoring(self, wait_for_exit=False):
        t = self.voltage_monitor_thread
        self.voltage_stop_event.set()

        if t is not None:
            t.stop()
            stopped = t.wait(30000) if wait_for_exit else t.wait(2000)
            if not stopped:
                if wait_for_exit:
                    raise TimeoutError("Voltage monitor did not stop within 30000 ms; PSU cleanup was not started")
                _ORPHAN_THREADS.append(t)
            else:
                self.voltage_monitor_thread = None
        else:
            self.voltage_monitor_thread = None

        # Reset readings to zero once monitoring stops
        self.voltage_value = 0.0
        self.current_value = 0.0
        self.update_voltage_label()

        print("[WORKER] Voltage monitor stopped")

    
    
    def register_test_result(self, result: str):
        """
        Call this after every individual test.
        If any test FAILS → overall becomes FAIL permanently.
        """
        if result and result.upper() == "FAIL":
            self.overall_test_passed = False
    
    
    def show_validation_error(self, message: str):
        """
        Display validation error message in a custom-styled popup dialog.
        
        Args:
            message: Error message to display
        """
        dlg = QDialog(self)
        dlg.setWindowTitle("Validation Error")
        dlg.setModal(True)
        dlg.setFixedWidth(420)
        dlg.setStyleSheet("QDialog { background-color: #ffffff; }")

        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(24, 20, 24, 24)
        layout.setSpacing(16)

        # ── Icon (info.png inside a soft red circle, matching the reference UI) ──
        icon_label = QLabel()
        icon_label.setAlignment(Qt.AlignCenter)
        icon_label.setFixedSize(72, 72)
        icon_label.setStyleSheet("""
            QLabel {
                background-color: #fee2e2;
                border-radius: 36px;
            }
        """)
        icon_pixmap = QPixmap(str(RESOURCES_DIR / "info.png"))
        if not icon_pixmap.isNull():
            icon_label.setPixmap(
                icon_pixmap.scaled(40, 40, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            )
        icon_row = QHBoxLayout()
        icon_row.addStretch()
        icon_row.addWidget(icon_label)
        icon_row.addStretch()
        layout.addLayout(icon_row)

        # ── Title ──
        title_label = QLabel("Validation Error")
        title_label.setFont(QFont("Arial", 15, QFont.Bold))
        title_label.setAlignment(Qt.AlignCenter)
        title_label.setStyleSheet("color: #d32f2f; background-color: transparent; border: none;")
        layout.addWidget(title_label)

        # ── Message ──
        body_label = QLabel(message)
        body_label.setWordWrap(True)
        body_label.setAlignment(Qt.AlignCenter)
        body_label.setFont(QFont("Arial", 10))
        body_label.setStyleSheet("color: #374151; background-color: transparent; border: none;")
        layout.addWidget(body_label)

        # ── OK button, centered ──
        ok_row = QHBoxLayout()
        ok_row.addStretch()
        ok_btn = QPushButton("OK")
        ok_btn.setFixedSize(120, 40)
        ok_btn.setFont(QFont("Arial", 10, QFont.Bold))
        ok_btn.setCursor(Qt.PointingHandCursor)
        ok_btn.setStyleSheet("""
            QPushButton {
                background-color: #1a5da8;
                color: white;
                border: none;
                border-radius: 6px;
            }
            QPushButton:hover { background-color: #154a8a; }
            QPushButton:pressed { background-color: #0f3860; }
        """)
        ok_btn.clicked.connect(dlg.accept)
        ok_row.addWidget(ok_btn)
        ok_row.addStretch()
        layout.addLayout(ok_row)

        dlg.exec_()

    # ========================================================================
    # PSU AUTOMATION METHODS (DP832 DATASHEET COMPLIANT)
    # ========================================================================
    from psu.psu_helpers import find_psu
  
    def _psu_transaction(self, operation):
        """Run related PSU I/O under the ConnectionWorker's shared lock."""
        owner = getattr(self, "psu_owner", None)
        return run_psu_transaction(
            owner, getattr(self, "psu_lock", None), getattr(self, "psu_inst", None),
            operation, on_session=lambda inst: setattr(self, "psu_inst", inst),
        )

    def _ensure_psu_channel_off(self, channel: int, *, intentional: bool = True) -> bool:
        """Read, turn OFF if needed, then verify using the active recovery path."""
        if channel == 1 and intentional:
            self._ch1_output_enabled = False
            self._ch1_intent_version = getattr(self, "_ch1_intent_version", 0) + 1
        state = str(self.psu_send_command(f":OUTP? CH{channel}")).strip().upper()
        if state in ("0", "OFF"):
            return True
        if state not in ("1", "ON"):
            return False
        self.psu_send_command(f":OUTP CH{channel},OFF")
        # run_screen_psu_command reconciles the state before writing and
        # verifies the OFF readback before returning.
        return True

    def _start_psu_reconnect_once(self, max_attempts=10, delay=5.0):
        """Start the existing reconnect path once, retaining its worker handle."""
        if self.abort_event.is_set():
            return None
        lock = getattr(self, "_psu_reconnect_start_lock", None)
        if lock is None:
            lock = self._psu_reconnect_start_lock = threading.Lock()
        with lock:
            current = getattr(self, "_psu_reconnect_thread", None)
            if current is not None and current.is_alive():
                return current
            if getattr(self, "_reconnect_in_progress", False):
                return current
            self._psu_error_handled = True
            self._psu_ready_event.clear()
            worker = threading.Thread(
                target=self._background_reconnect,
                kwargs={"max_attempts": max_attempts, "delay": delay},
                daemon=True,
                name="FullTest-PSU-reconnect",
            )
            self._psu_reconnect_thread = worker
            track_worker(worker, label="FullTestPSUReconnect", screen=self,
                         registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))
            worker.start()
            return worker

    def psu_send_command(self, command: str, _retries: int = 3, critical: bool = True) -> str:
        return run_screen_psu_command(
            self, command, retries=_retries, critical=critical,
        )

    def _background_reconnect(self, max_attempts: int = 10, delay: float = 5.0):
        gate = get_psu_recovery_lock(getattr(self, "psu_owner", None), getattr(self, "psu_lock", None))
        gate.acquire()
        try:
            return self._background_reconnect_exclusive(max_attempts, delay)
        finally:
            gate.release()

    def _enable_ch3_and_sync_istj(self):
        """Read actual CH3 state, enable only when needed, then sync once."""
        started = time.monotonic()
        print(f"[RELAY RECOVERY] CH3 state check start thread_id={threading.get_ident()}")
        if self.abort_event.is_set():
            return "ABORTED"
        try:
            def read_ch3(inst):
                if self.abort_event.is_set():
                    raise RuntimeError("Abort requested before CH3 state check")
                raw = str(inst.query(":OUTP? CH3")).strip().upper()
                if raw in ("1", "ON"):
                    return "ON"
                if raw in ("0", "OFF"):
                    return "OFF"
                raise RuntimeError(f"CH3 state response was invalid: {raw!r}")

            ch3_state = self._psu_transaction(read_ch3)
            print(f"[RELAY RECOVERY] CH3 state: {ch3_state}")
            if self.abort_event.is_set():
                return "ABORTED"
            def arm_ch3_ocp(inst):
                if self.abort_event.is_set():
                    raise RuntimeError("Abort requested before CH3 OCP setup")
                if ch3_state == "OFF":
                    inst.write("SOUR3:VOLT 5.0")
                    inst.write("SOUR3:CURR 1.0")
                inst.write("SOUR3:CURR:PROT 1.2")
                inst.write("SOUR3:CURR:PROT:STAT ON")
                if ch3_state == "OFF":
                    inst.write("SOUR3:CURR:PROT:CLE")
                    inst.write(":OUTP CH3,ON")
                    if self.abort_event.is_set():
                        raise RuntimeError("Abort requested during CH3 enable")
                    state = str(inst.query(":OUTP? CH3")).strip().upper()
                    if state not in ("1", "ON"):
                        raise RuntimeError(f"CH3 ON was not confirmed (readback={state!r})")
            if ch3_state == "OFF":
                print("[RELAY RECOVERY] CH3 ON command and verification")
            self._psu_transaction(arm_ch3_ocp)
        except Exception as exc:
            if self.abort_event.is_set():
                return "ABORTED"
            _worker_diagnostic(self, f"PSU CH3 enable/verification failed: {type(exc).__name__}: {exc}")
            print(f"[RELAY RECOVERY] Recovery failed at stage CH3 state/ON: {exc}")
            return "CH3_FAILED"

        if self.abort_event.is_set():
            return "ABORTED"
        print(f"[RELAY RECOVERY] CH3 confirmed ON; preparing ISTJ serial synchronization elapsed_s={time.monotonic()-started:.3f}")
        return self._sync_istj_once()

    def _sync_istj_once(self, recover_connection: bool = False):
        """Use the authoritative owner for one SYNC, optionally after COM discovery."""
        sync_started = time.monotonic()
        if self.abort_event.is_set():
            return "ABORTED"
        try:
            if recover_connection:
                print(f"[ISTJ RECOVERY] Reconnect started thread_id={threading.get_ident()}")
                readiness = STM32RelayController.recover_and_sync_once(
                    screen=self, abort_event=self.abort_event,
                )
                print(f"[ISTJ RECOVERY] Reconnect completed status={readiness} thread_id={threading.get_ident()}")
            else:
                print(f"[ISTJ SYNC] Serial session availability checked thread_id={threading.get_ident()}")
                sync_ok = STM32RelayController.sync()
                if sync_ok:
                    readiness = "SYNC_CONFIRMED"
                else:
                    readiness = "CONTROLLER_UNAVAILABLE"
                    print(
                        f"[ISTJ SYNC] Transmission failed before a valid result: "
                        f"{getattr(STM32RelayController, '_last_sync_error', '') or 'controller unavailable'}"
                    )
        except Exception as exc:
            _worker_diagnostic(self, f"ISTJ synchronization failed: {type(exc).__name__}: {exc}")
            return "CONTROLLER_UNAVAILABLE"
        if self.abort_event.is_set():
            return "ABORTED"
        result = readiness if readiness == "SYNC_CONFIRMED" else "CONTROLLER_UNAVAILABLE"
        print(
            f"[RELAY RECOVERY] ISTJ response: {result} "
            f"elapsed_s={time.monotonic()-sync_started:.3f} thread_id={threading.get_ident()}"
        )
        return result

    def _recover_istj_sync_before_popup(self, initial_status: str) -> str:
        """Try the existing Retry recovery once before asking the operator.

        Both the automatic attempt and later popup Retry use the same bounded
        authoritative COM discovery/SYNC operation. This runs in the existing
        PSU reconnect worker, so it cannot race a second ISTJ recovery worker.
        """
        successful = ("SYNC_CONFIRMED",)
        if self.abort_event.is_set() or initial_status == "ABORTED":
            return "ABORTED"
        readiness = initial_status
        if readiness in successful:
            return readiness

        if readiness == "CONTROLLER_UNAVAILABLE":
            print(
                f"[ISTJ RECOVERY] Initial discovery unavailable; automatic Retry started "
                f"thread_id={threading.get_ident()}"
            )
            readiness = self._sync_istj_once(recover_connection=True)
            if self.abort_event.is_set() or readiness == "ABORTED":
                return "ABORTED"
            print(
                f"[ISTJ RECOVERY] Automatic Retry "
                f"{'succeeded' if readiness in successful else 'failed'} "
                f"status={readiness} thread_id={threading.get_ident()}"
            )

        while readiness not in successful:
            if self.abort_event.is_set():
                return "ABORTED"
            print("[RELAY RECOVERY] ISTJ COM/SYNC unavailable; showing serial communication popup")
            choice = STM32RelayController._handle_relay_command_failure()
            if self.abort_event.is_set():
                print(
                    f"[ISTJ RECOVERY] Cancellation received from operator Abort "
                    f"source={self._abort_source!r} thread_id={threading.get_ident()}"
                )
                return "ABORTED"
            if choice == "abort":
                self._abort_source = "Relay Communication popup Abort"
                self.abort_event.set()
                print("[FULL TEST] Operator abort event set by explicit Abort result")
                return "ABORTED"
            if choice != "retry":
                print(
                    f"[ISTJ RECOVERY] Popup returned {choice!r}; "
                    "recovery remains retryable and cancellation stays clear"
                )
                time.sleep(0.2)
                continue
            if self.abort_event.is_set():
                return "ABORTED"
            print(
                f"[ISTJ RECOVERY] Operator Retry requested; cancellation not requested "
                f"thread_id={threading.get_ident()}"
            )
            # Exact same operation as the automatic Retry above.
            readiness = self._sync_istj_once(recover_connection=True)
            if self.abort_event.is_set() or readiness == "ABORTED":
                return "ABORTED"
        return readiness

    def _inspect_authoritative_psu_for_relay_recovery(self):
        """Return (session_valid, CH3_state) from the PSU owner's live handle."""
        if self.abort_event.is_set():
            return False, None

        def inspect(inst):
            identity = str(inst.query("*IDN?")).strip()
            if "DP832" not in identity.upper():
                raise RuntimeError(f"PSU identity is not a DP832: {identity!r}")
            state = str(inst.query(":OUTP? CH3")).strip().upper()
            if state in ("1", "ON"):
                return True, "ON"
            if state in ("0", "OFF"):
                return True, "OFF"
            raise RuntimeError(f"CH3 state response was invalid: {state!r}")

        try:
            # run_psu_transaction resolves the authoritative owner handle
            # while holding its shared recovery and I/O locks.
            return self._psu_transaction(inspect)
        except Exception as exc:
            print(f"[RELAY RECOVERY] PSU session invalid: {type(exc).__name__}: {exc}")
            return False, None

    def _recover_relay_failure(self, relay_name: str) -> str:
        """Choose the Full Test recovery path from live PSU session and CH3 state."""
        started = time.monotonic()
        print(f"[RELAY RECOVERY] Relay failure detected relay={relay_name} thread_id={threading.get_ident()}")
        print(
            f"[RELAY RECOVERY] PSU session generation="
            f"{getattr(getattr(self, 'psu_owner', None), 'psu_session_generation', None)} "
            f"relay={relay_name}"
        )
        if self.abort_event.is_set():
            print("[RELAY RECOVERY] Abort received")
            return "abort"

        # A listener-owned recovery may already be active. Wait only for that
        # specific worker and within its bounded deadline; do not manufacture
        # a second recovery worker or wait on a stale event with no owner.
        reconnect_worker = getattr(self, "_psu_reconnect_thread", None)
        reconnect_worker_alive = bool(
            reconnect_worker is not None and reconnect_worker.is_alive()
        )
        if (getattr(self, "_reconnect_in_progress", False)
                and not self._psu_ready_event.is_set()
                and not reconnect_worker_alive):
            # No live owner can signal the cleared event. Treat this as stale
            # coordination state, then inspect the PSU instead of waiting.
            print("[RELAY RECOVERY] Clearing stale PSU recovery state with no live worker")
            self._reconnect_in_progress = False
            self._reconnect_deadline = None
            self._psu_error_handled = False
            self._psu_ready_event.set()
        if (getattr(self, "_reconnect_in_progress", False)
                and not self._psu_ready_event.is_set()
                and (reconnect_worker_alive
                     or getattr(self, "_reconnect_deadline", None) is not None)):
            deadline = min(
                time.monotonic() + 300.0,
                getattr(self, "_reconnect_deadline", None) or (time.monotonic() + 300.0),
            )
            while not self._psu_ready_event.wait(0.1):
                if self.abort_event.is_set():
                    return "abort"
                if time.monotonic() >= deadline:
                    self.abort_event.set()
                    self._psu_ready_event.set()
                    print("[RELAY RECOVERY] Recovery failed at stage PSU reconnect wait (timeout)")
                    return "abort"
            return "retry" if not self.abort_event.is_set() else "abort"

        session_valid, ch3_state = self._inspect_authoritative_psu_for_relay_recovery()
        if self.abort_event.is_set():
            return "abort"
        if not session_valid:
            print("[RELAY RECOVERY] Selected path: PSU_SESSION_INVALID")
            worker = self._start_psu_reconnect_once(max_attempts=5, delay=1.0)
            if worker is None and not self.abort_event.is_set():
                print("[RELAY RECOVERY] Recovery failed at stage PSU reconnect (worker unavailable)")
                return "abort"
            deadline = time.monotonic() + 300.0
            while not self._psu_ready_event.wait(0.1):
                if self.abort_event.is_set():
                    return "abort"
                if time.monotonic() >= deadline:
                    self.abort_event.set()
                    self._psu_ready_event.set()
                    print("[RELAY RECOVERY] Recovery failed at stage PSU reconnect (timeout)")
                    return "abort"
            if self.abort_event.is_set():
                return "abort"
            return "retry" if self._relay_recovery_pending_current_command else "abort"

        print("[RELAY RECOVERY] PSU session valid")
        print(f"[RELAY RECOVERY] CH3 state: {ch3_state}")
        if ch3_state == "ON":
            print("[RELAY RECOVERY] Selected path: CH3_ALREADY_ON")
            # After the operator selects Retry, explicitly rediscover and
            # publish ISTJ through the registry before transmitting SYNC.
            # The first pass only probes the current authoritative session.
            status = self._sync_istj_once()
            if self.abort_event.is_set() or status == "ABORTED":
                return "abort"
            if status == "SYNC_CONFIRMED":
                print(f"[RELAY RECOVERY] ISTJ response: {status}")
                if self._relay_recovery_snapshot_required:
                    return self._complete_relay_snapshot_recovery(relay_name, status, started)
                self._relay_recovery_resume_pending = True
                return "retry"
            print("[RELAY RECOVERY] ISTJ controller unavailable; using serial retry handling")
            return "prompt"

        print("[RELAY RECOVERY] Selected path: CH3_WAS_OFF")
        self._relay_recovery_snapshot_required = True
        readiness = self._enable_ch3_and_sync_istj()
        if self.abort_event.is_set() or readiness == "ABORTED":
            return "abort"
        if readiness != "SYNC_CONFIRMED":
            print(f"[RELAY RECOVERY] Recovery failed at stage CH3/SYNC status={readiness}")
            return "prompt"
        return self._complete_relay_snapshot_recovery(relay_name, readiness, started)

    def _recover_istj_after_retry(self, relay_name: str) -> str:
        """Run one bounded ISTJ rediscovery/SYNC step; caller owns popup policy."""
        started = time.monotonic()
        thread_id = threading.get_ident()
        if self.abort_event.is_set():
            print(
                f"[ISTJ RECOVERY] Cancellation requested: true source="
                f"{getattr(self, '_abort_source', 'unknown')} thread_id={thread_id}"
            )
            return "abort"
        print(
            f"[ISTJ RECOVERY] COM discovery started relay={relay_name} "
            f"thread_id={thread_id}"
        )
        readiness = self._sync_istj_once(recover_connection=True)
        if self.abort_event.is_set() or readiness == "ABORTED":
            print(
                f"[ISTJ RECOVERY] COM discovery cancelled source="
                f"{getattr(self, '_abort_source', 'unknown')} "
                f"elapsed_s={time.monotonic()-started:.3f} thread_id={thread_id}"
            )
            return "abort"
        print(
            f"[ISTJ RECOVERY] COM discovery completed status={readiness} "
            f"elapsed_s={time.monotonic()-started:.3f} thread_id={thread_id}"
        )
        if readiness != "SYNC_CONFIRMED":
            return "failed"
        if self._relay_recovery_snapshot_required:
            return self._complete_relay_snapshot_recovery(relay_name, readiness)
        self._relay_recovery_resume_pending = True
        return "retry"

    def _complete_relay_snapshot_recovery(self, relay_name, readiness, started=None):
        """Restore saved relay state before the interrupted operation."""
        if self.abort_event.is_set() or readiness != "SYNC_CONFIRMED":
            return "abort" if self.abort_event.is_set() else "prompt"
        started = started or time.monotonic()
        print(f"[RELAY RECOVERY] Previous relay restoration started relay={relay_name}")
        if not self._restore_relays_after_confirmed_sync(readiness):
            print("[RELAY RECOVERY] Recovery failed at stage previous relay restoration")
            return "prompt"
        if self.abort_event.is_set():
            return "abort"
        self._pending_ch1_restore_after_relay = bool(self._ch1_output_enabled)
        self._pending_ch1_intent_version = getattr(self, "_ch1_intent_version", 0)
        self._relay_recovery_pending_current_command = True
        self._relay_recovery_resume_pending = True
        print(f"[RELAY RECOVERY] Interrupted relay queued for acknowledged restore relay={relay_name}")
        print(f"[RELAY RECOVERY] Previous relay restoration completed elapsed_s={time.monotonic()-started:.3f}")
        return "retry"

    def _restore_relays_after_confirmed_sync(self, readiness):
        """Restore the saved snapshot only after an accepted ISTJ sync result."""
        if self.abort_event.is_set() or readiness != "SYNC_CONFIRMED":
            return False
        started = time.monotonic()
        print(f"[PSU RELAY RECOVERY] saved relay restore start sync={readiness}")
        for round_num in range(1, 4):
            if self.abort_event.is_set():
                return False
            if RelayStateTracker.restore_all(self, readiness_confirmed=True):
                print(f"[PSU RELAY RECOVERY] saved relay restore acknowledged elapsed_s={time.monotonic()-started:.3f}")
                return True
            if round_num < 3:
                time.sleep(1.0)
        print(f"[PSU RELAY RECOVERY] saved relay restore failed elapsed_s={time.monotonic()-started:.3f}")
        return False

    def _background_reconnect_exclusive(self, max_attempts: int = 10, delay: float = 5.0):
        lock = getattr(self, "_reconnect_lock", None)
        if lock is None:
            return
        acquired = lock.acquire(blocking=False)
        if not acquired:
            print("[PSU RECONNECT] Already in progress — skipping")
            return
        self._reconnect_in_progress = True
        self._psu_ready_event.clear()
        my_generation = self._reconnect_generation
        self._reconnect_deadline = time.monotonic() + 300.0
        restore_ch1_after_relay = bool(getattr(self, "_ch1_output_enabled", False))
        ch1_intent_version = getattr(self, "_ch1_intent_version", 0)
        try:
            self.voltage_stop_event.set()
            t = self.voltage_monitor_thread
            self.voltage_monitor_thread = None
            if t is not None:
                t.stop()
                if t is not QThread.currentThread():
                    t.wait(3000)

            saved_psu_resource = None
            try:
                if self.psu_inst:
                    saved_psu_resource = self.psu_inst.resource_name
            except Exception:
                pass
            try:
                if self.psu_inst:
                    with self.psu_lock:
                        if self.psu_owner is not None:
                            publish = getattr(self.psu_owner, "publish_psu_session", None)
                            if callable(publish):
                                publish(None, "Full Test reconnect replacing PSU session")
                            else:
                                self.psu_owner.psu_inst = None
                        self.psu_inst.close()
            except Exception:
                pass
            self.psu_inst = None
            # Do NOT close self.rm here — it may be the same underlying VISA
            # session the oscilloscope's ResourceManager shares on this backend.
            # Closing it here has been observed to silently kill osc_conn's live
            # session, causing a false oscilloscope disconnect right after a PSU
            # reconnect. self.rm stays open and gets reused for the reconnect.

            saved_channel = getattr(self, "current_channel", 1) or 1
            self._psu_disconnect_toast_signal.emit()

            self._awaiting_reconnect_ack = True
            self._reconnect_event.clear()

            self._queue_popup(
                "⚠ PSU Disconnected",
                "The PSU connection has been lost.\n\n"
                "Please ensure:\n"
                "  • PSU USB cable is firmly connected\n"
                "  • PSU power switch is ON\n"
                "  • All power cables are seated properly\n\n"
                "Click OK when PSU is connected and ready — "
                "the system will then attempt to reconnect automatically.",
                None, "ok", None,
                callback=lambda result, popup: self._reconnect_event.set()
            )

            if not self._wait_for_reconnect_ack():
                return
            self._awaiting_reconnect_ack = False
            self.log_signal.emit("🔌 Operator confirmed PSU ready — attempting reconnect...", False)

            import pyvisa as _pyvisa
            if self.rm is None:
                self.rm = _pyvisa.ResourceManager()

            failure_reason = getattr(self, "_last_psu_transport_error", "The Rigol DP832 session stopped responding.")
            attempt = 0
            while True:
                if self._reconnect_should_abort(my_generation):
                    return
                if attempt and not self._request_instrument_retry("PSU", failure_reason):
                    return
                attempt += 1
                print(f"[PSU RECONNECT] Attempt {attempt}/{max_attempts}...")
                time.sleep(delay)
                try:
                    from psu.psu_helpers import find_psu_specific
                    new_inst = None
                    if saved_psu_resource:
                        new_inst = find_psu_specific(saved_psu_resource, rm=self)
                    if not new_inst:
                        new_inst = self.find_psu()   # fallback: full scan
                    if not new_inst:
                        failure_reason = "The saved PSU address and targeted DP832 discovery returned no validated instrument."
                        continue
                    self._adopt_psu_session(new_inst)

                    if self._reconnect_should_abort(my_generation):
                        self.log_signal.emit(
                            "[PSU RECONNECT] Abort/close active - refusing to restore outputs", True
                        )
                        self._shutdown_reconnect_outputs("reconnect aborted")
                        return

                    self._safe_set_remote();                       time.sleep(0.2)

                    # ── Step 1: turn OFF CH1 and CH3 first ──
                    self._psu_transaction(lambda inst: inst.write("SYST:LOCK ON"))
                    time.sleep(0.1)
                    def ensure_recovered_ch1_off(inst):
                        state = str(inst.query(":OUTP? CH1")).strip().upper()
                        if state in ("0", "OFF"):
                            return True
                        if state not in ("1", "ON"):
                            return False
                        inst.write(":OUTP CH1,OFF")
                        return str(inst.query(":OUTP? CH1")).strip().upper() in ("0", "OFF")
                    if not self._psu_transaction(ensure_recovered_ch1_off):
                        raise RuntimeError("CH1 OFF could not be verified before ISTJ recovery")
                    self._ch1_output_enabled = False

                    time.sleep(0.2)

                    if self._reconnect_should_abort(my_generation):
                        self.log_signal.emit(
                            "[PSU RECONNECT] Abort/close active - refusing to restore outputs", True
                        )
                        self._shutdown_reconnect_outputs("reconnect aborted mid-restore")
                        return

                    readiness = self._enable_ch3_and_sync_istj()
                    readiness = self._recover_istj_sync_before_popup(readiness)
                    if readiness == "ABORTED" or self.abort_event.is_set():
                        self._psu_ready_event.set()
                        return
                    if readiness != "SYNC_CONFIRMED":
                        self._psu_ready_event.set()
                        self.log_signal.emit(
                            f"[RELAY RECOVERY] ISTJ recovery stopped without Abort: {readiness}", True
                        )
                        return

                    self._psu_error_handled = False
                    # Do not pause after a successful sync for another
                    # operator acknowledgement. Recovery continues directly
                    # to the saved relay snapshot, then the interrupted relay.
                    self._awaiting_reconnect_ack = False
                    self.log_signal.emit("[RELAY RECOVERY] PSU validated; restoring saved relay states.", False)

                    if self._reconnect_should_abort(my_generation):
                        self._shutdown_reconnect_outputs("reconnect cancelled before relay restore")
                        return

                    relay_ok = self._restore_relays_after_confirmed_sync(readiness)

                    if not relay_ok:
                        MAX_RESTORE_ROUNDS = 3
                        failed = ", ".join(
                            g.upper() for g in getattr(RelayStateTracker, "last_restore_failures", [])
                        ) or "unknown"
                        self.log_signal.emit(
                            f"❌ Relay restoration failed after {MAX_RESTORE_ROUNDS} attempts. "
                            f"Failed relay(s): {failed}. Test remains paused.",
                            True,
                        )
                        self._awaiting_reconnect_ack = True
                        self._reconnect_event.clear()
                        restore_choice = {"retry": False}
                        self._queue_popup(
                            "❌ Relay Restoration Failed",
                            f"Could not confirm relay states after PSU reconnect.\n\n"
                            f"Failed relay(s): {failed}\n\n"
                            "Check the relay/USB cable, then choose Retry or Abort Test.",
                            None, "retry_abort", None,
                            callback=lambda result, popup: (
                                restore_choice.__setitem__("retry", result == 1),
                                self._reconnect_event.set(),
                            )
                        )
                        if not self._wait_for_reconnect_ack():
                            return
                        self._awaiting_reconnect_ack = False
                        if restore_choice["retry"] and not self.abort_event.is_set():
                            continue
                        self._disconnect_in_progress = True
                        self.abort_event.set()
                        self._psu_ready_event.set()
                        self._psu_reconnect_failed_signal.emit()
                        return

                    # Hand off to the interrupted relay only after CH3, ISTJ
                    # synchronization, and all saved relay ACKs are confirmed.
                    # CH1 restoration is deferred until that relay is ACKed.
                    if self.abort_event.is_set():
                        return
                    self._pending_ch1_restore_after_relay = restore_ch1_after_relay
                    self._pending_ch1_intent_version = ch1_intent_version
                    self._relay_recovery_pending_current_command = True
                    self._relay_recovery_resume_pending = True
                    # The saved snapshot was just restored successfully.
                    # A later serial-only retry must not repeat PSU recovery
                    # or restore the whole snapshot a second time.
                    self._relay_recovery_snapshot_required = False
                    if not restore_ch1_after_relay:
                        self.log_signal.emit(
                            "[PSU RECONNECT] CH1 was not ON before interruption; leaving it OFF.",
                            False,
                        )
                    self.voltage_stop_event.clear()
                    self.start_voltage_monitoring()

                    # ── keep your existing "✅ PSU Reconnected Successfully" popup + wait here, unchanged ──

                    self._psu_ready_event.set()        # only reached on confirmed restore
                    self.log_signal.emit("▶ PSU reconnected — test resuming.", False)
                    return

                except Exception as exc:
                    failure_reason = f"{type(exc).__name__}: {exc}"
                    self._last_psu_transport_error = failure_reason
                    print(f"[PSU RECONNECT] Attempt {attempt} failed: {exc}")
                    self.log_signal.emit(
                        f"PSU recovery attempt {attempt} failed. Technical details are in the terminal log.", True
                    )

            # All attempts failed
            print("[PSU RECONNECT] ✗ All attempts failed — aborting test")
            self.log_signal.emit(
                "❌ PSU reconnect: all rediscovery attempts failed — see attempt log above.", True
            )
            self.log_signal.emit("❌ PSU reconnect failed — test aborted.", True)
            self._disconnect_in_progress = True
            self.abort_event.set()
            cancel_inspection = getattr(self, "_cancel_inspection_pause", None)
            if cancel_inspection:
                cancel_inspection()
            self.voltage_stop_event.set()
            self._psu_reconnect_failed_signal.emit()

        finally:
            self._reconnect_in_progress = False
            self._reconnect_deadline = None
            if self.abort_event.is_set():
                self._psu_ready_event.set()
            lock.release()

    def _show_psu_failed_dialog(self):
        self._force_close_all_dialogs()
        msg = QMessageBox(self)
        msg.setIcon(QMessageBox.Critical)
        msg.setWindowTitle("PSU Disconnected")
        msg.setText(
            "PSU could not be reconnected after multiple attempts.\n"
            "Test aborted. Please check the PSU connection and restart."
        )
        msg.setStandardButtons(QMessageBox.Ok)
        msg.buttonClicked.connect(
            lambda _: (
                self.return_to_connection.emit(),
                QTimer.singleShot(100, self.close),
            )
        )
        msg.exec_()
    # AFTER the closing of _show_psu_failed_dialog method, ADD:

    def _show_psu_disconnect_toast(self):
        """Non-blocking top-right toast when PSU disconnects."""
        toast = QWidget(self, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        toast.setAttribute(Qt.WA_DeleteOnClose)
        toast.setAttribute(Qt.WA_ShowWithoutActivating)
        toast.setFixedWidth(320)
        toast.setStyleSheet("""
            QWidget {
                background-color: #1e1e2e;
                border: 1px solid #d32f2f;
                border-radius: 8px;
            }
            QLabel { border: none; background: transparent; }
        """)
        layout = QVBoxLayout(toast)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(4)
        title_row = QHBoxLayout()
        icon_lbl = QLabel("⚠")
        icon_lbl.setStyleSheet("color:#d32f2f; font-size:14px;")
        title_lbl = QLabel("PSU Disconnected")
        title_lbl.setFont(QFont("Arial", 9, QFont.Bold))
        title_lbl.setStyleSheet("color:#f38ba8;")
        close_btn = QPushButton("✕")
        close_btn.setFixedSize(20, 20)
        close_btn.setStyleSheet("""
            QPushButton { background:transparent; color:#585b70; border:none; font-size:11px; }
            QPushButton:hover { color:#cdd6f4; }
        """)
        close_btn.clicked.connect(toast.close)
        title_row.addWidget(icon_lbl)
        title_row.addWidget(title_lbl, 1)
        title_row.addWidget(close_btn)
        layout.addLayout(title_row)
        body_lbl = QLabel("PSU connection lost. Attempting to reconnect automatically…")
        body_lbl.setWordWrap(True)
        body_lbl.setStyleSheet("color:#cdd6f4; font-size:8pt;")
        layout.addWidget(body_lbl)
        toast.adjustSize()
        pr = self.geometry()
        toast.move(pr.right() - toast.width() - 16, pr.top() + 80)
        toast.show()
        self._psu_toast = toast
        QTimer.singleShot(8000, toast.close)    
        
    def _queue_popup(self, title, message, image_path, buttons, timer_seconds, callback=None):
        device_popup = any(token in str(title).lower() for token in (
            "psu disconnected", "dmm connection lost", "oscilloscope connection required",
        ))
        if "oscilloscope connection required" in str(title).lower() and buttons == "ok":
            buttons = "retry_abort"
            reason = getattr(self, "_last_osc_transport_error", None)
            message = (
                "The Tektronix TBS1072C is not responding. Verify that it is powered ON, "
                "the USB cable is secure at both the scope and PC, and the scope is detected by the computer.\n\n"
                f"Recovery failure reason: {reason or 'Oscilloscope transport/session validation failed.'}\n\n"
                "Retry Connection runs the existing scope recovery. Abort Test / Close stops the test."
            )
        elif "dmm connection lost" in str(title).lower():
            reason = getattr(self, "_last_dmm_transport_error", None)
            if reason and reason not in message:
                message = f"{message}\n\nRecovery failure reason: {reason}"
        elif "psu disconnected" in str(title).lower():
            if buttons == "ok":
                buttons = "retry_abort"
            message = (
                "Automatic recovery was unsuccessful. Check that the PSU is powered ON, "
                "the USB cable is secure at both ends, and Windows recognizes its USBTMC connection.\n\n"
                "Retry Connection runs the existing PSU recovery. Abort Test / Close stops the test."
            )
        if device_popup and callback is not None:
            original_callback = callback

            def callback(result, popup):
                if result != 1 and "dmm connection lost" not in str(title).lower():
                    self.abort_event.set()
                    QTimer.singleShot(0, self.abort_test)
                original_callback(result, popup)

        with self._popup_queue_lock:
            self._popup_queue.append((title, message, image_path, buttons, timer_seconds, callback))
        self._trigger_queue_signal.emit()
    def update_active_popup(self, html_text: str):
        popup = getattr(self, "active_popup", None)
        if popup is not None:
            try:
                popup.set_dynamic_text(html_text)
            except Exception:
                pass
    def _process_popup_queue(self):
        if self._popup_busy:
            return

        # Once an abort has started, no more test-flow popups should ever
        # appear — drop anything left queued instead of showing it.
        if self.abort_event.is_set():
            with self._popup_queue_lock:
                self._popup_queue.clear()
            return

        with self._popup_queue_lock:
            if not self._popup_queue:
                return
            title, message, image_path, buttons, timer_seconds, callback = self._popup_queue.pop(0)

        self._popup_busy = True

        try:
            popup = OperatorInfoPopup(
                title=title, message=message, image_path=image_path,
                buttons=buttons, timer_seconds=timer_seconds, parent=self,
                split_retry_buttons=(buttons == "retry_abort" and "psu disconnected" in str(title).lower()),
            )
            if (buttons == "retry_abort" and any(token in str(title).lower() for token in (
                    "psu disconnected", "dmm connection lost", "oscilloscope connection required"))):
                popup.retry_btn.setText("Retry Connection")
                popup.abort_btn.setText("Abort Test / Close")
        except RuntimeError:
            # Parent window itself is mid-teardown — nothing to show.
            self._popup_busy = False
            return

        self.active_popup = popup

        def handle_result(result):
            self._popup_busy = False
            if callback:
                try:
                    callback(result, popup)
                except RuntimeError:
                    pass   # popup's Qt widget was already destroyed
                except Exception:
                    pass
            self._trigger_queue_signal.emit()

        popup.finished.connect(handle_result)
        popup.setWindowModality(Qt.NonModal)
        popup.setWindowFlags(popup.windowFlags() | Qt.WindowStaysOnTopHint)
        try:
            popup.show()
        except RuntimeError:
            pass
        
    def safe_handle_disconnect(self):
        if getattr(self, "_disconnect_done", False):
            return
        if getattr(self, "_reconnect_in_progress", False):
            return
        self._disconnect_done = True
        self.abort_event.set()
        cancel_inspection = getattr(self, "_cancel_inspection_pause", None)
        if cancel_inspection:
            cancel_inspection()
        self.voltage_stop_event.set()
        print("[SAFE DISCONNECT] Test aborted due to unrecoverable PSU error") 

    def freeze_psu_front_panel(self):
        """
        Lock PSU front panel to prevent manual changes during automation.
        
        SCPI Command: SYST:LOCK ON (DP832 Datasheet §5.2)
        """
        self.psu_send_command(PSUCommands.SYSTEM_LOCK_ON)
        _psu_terminal_log("PSU front panel LOCKED (SYST:LOCK ON)")

    def _safe_set_remote(self):
        try:
            with self.psu_lock:
                if self.psu_inst:
                    self.psu_inst.write("SYST:REM")
        except Exception as e:
            print(f"[PSU] SYST:REM suppressed (already remote or benign): {e}")
    
    def unfreeze_psu_front_panel(self):
        """
        Unlock PSU front panel to allow manual changes.
        
        SCPI Command: SYST:LOCK OFF (DP832 Datasheet §5.2)
        """
        self.psu_send_command(PSUCommands.SYSTEM_LOCK_OFF)
        _psu_terminal_log("PSU front panel UNLOCKED (SYST:LOCK OFF)")
    def _safe_shutdown_all_psu_channels(self, context: str = "") -> PSUChannelShutdownResult:
        """
        Single authoritative PSU emergency shutdown path.
        Used by abort_test_internal, closeEvent (all paths), and
        on_device_disconnected. Never trusts a stale psu_inst blindly,
        never claims success it didn't actually achieve, and sets
        _psu_shutdown_in_progress immediately so any in-flight reconnect
        thread refuses to restore outputs.
        """
        self._ch1_output_enabled = False
        self._ch1_intent_version = getattr(self, "_ch1_intent_version", 0) + 1
        self._psu_shutdown_in_progress = True
        try:
            with self._psu_shutdown_lock:
                print(f"[PSU SHUTDOWN] Starting emergency shutdown ({context})")

                def unknown_channels(reason):
                    return PSUChannelShutdownResult({
                        ch: {
                            "write_succeeded": False,
                            "readback": None,
                            "verified_off": False,
                            "error": reason,
                        }
                        for ch in (1, 2, 3)
                    })

                def shutdown_on_session(inst):
                    """Run the complete sweep against one handle under the shared lock."""
                    inst.write("*CLS")
                    channel_results = {}
                    for ch in (1, 2, 3):
                        write_succeeded = False
                        readback = None
                        error = None
                        try:
                            inst.write(f"OUTP CH{ch},OFF")
                            write_succeeded = True
                            readback = inst.query(f"OUTP? CH{ch}").strip().upper()
                            verified = readback in ("OFF", "0")
                        except Exception as exc:
                            verified = False
                            error = f"{type(exc).__name__}: {exc}"
                        if error is None and not verified:
                            error = "OFF readback not verified"
                        channel_results[ch] = {
                            "write_succeeded": write_succeeded,
                            "readback": readback,
                            "verified_off": verified,
                            "error": error,
                        }
                    return channel_results

                try:
                    channel_results = self._psu_transaction(shutdown_on_session)
                    print("[PSU SHUTDOWN] Using current PSU connection")
                except Exception as e:
                    print(f"[PSU SHUTDOWN] Existing PSU handle unavailable - rediscovering PSU ({e})")
                    try:
                        if self.psu_owner is not None:
                            manager = getattr(self.psu_owner, "resource_managers", {}).get("psu")
                            resource = (
                                getattr(self.psu_inst, "resource_name", None)
                                or getattr(self.psu_owner, "psu_connection", None)
                            )
                            if manager is None:
                                raise RuntimeError("authoritative PSU ResourceManager is unavailable")
                            from psu.psu_helpers import find_psu, find_psu_specific
                            with self.psu_lock:
                                inst = (find_psu_specific(resource, rm=manager)
                                        if resource else find_psu(rm=manager))
                                if inst is not None:
                                    self._adopt_psu_session(inst)
                        else:
                            if self.rm is None:
                                import pyvisa as _pyvisa
                                self.rm = _pyvisa.ResourceManager()
                            inst = self.find_psu()
                        if inst:
                            if self.psu_owner is None:
                                self.psu_inst = inst
                            print("[PSU SHUTDOWN] Fresh PSU handle acquired for shutdown")
                        else:
                            print(
                                "[PSU SHUTDOWN] CRITICAL: PSU unavailable; channel state could not be commanded OFF"
                            )
                            return unknown_channels("PSU session unavailable; output state unknown")
                    except Exception as e:
                        print(f"[PSU SHUTDOWN] CRITICAL: PSU rediscovery failed - {e}")
                        return unknown_channels(f"PSU rediscovery failed: {type(e).__name__}: {e}")
                    try:
                        channel_results = self._psu_transaction(shutdown_on_session)
                    except Exception as retry_error:
                        return unknown_channels(
                            f"PSU shutdown transaction failed after rediscovery: "
                            f"{type(retry_error).__name__}: {retry_error}"
                        )

                for ch, result in channel_results.items():
                    print(
                        f"[PSU SHUTDOWN] CH{ch} OFF "
                        f"{'verified' if result['verified_off'] else 'NOT verified'} "
                        f"(write_succeeded={result['write_succeeded']}, OUTP?={result['readback']!r})"
                        f"{f'; error={result['error']}' if result['error'] else ''}"
                    )

                result = PSUChannelShutdownResult(channel_results)
                if result.success:
                    print(
                        f"[PSU SHUTDOWN] All PSU channels OFF successfully ({context})"
                    )
                else:
                    print(
                        f"[PSU SHUTDOWN] CRITICAL: one or more channels could not be confirmed OFF ({context})"
                    )
                return result
        finally:
            self._psu_shutdown_in_progress = False

    def _safe_shutdown_test_channels(self, context: str = "") -> bool:
        """Shut down and verify CH1/CH2 only; CH3 belongs to the ISTJ lifecycle."""
        self._psu_shutdown_in_progress = True
        try:
            return self._abort_shutdown_psu_ch1_ch2(context or "test cleanup", command_off=True)
        finally:
            self._psu_shutdown_in_progress = False

    def _abort_shutdown_psu_ch1_ch2(self, stage: str, command_off=True, verify_output=True) -> bool:
        """Shut down CH1/CH2 through the independent authoritative PSU owner."""
        if command_off:
            self._ch1_output_enabled = False
            self._ch1_intent_version = getattr(self, "_ch1_intent_version", 0) + 1
            from psu.psu_transactions import abort_shutdown_ch1_ch2
            owner = getattr(self, "psu_owner", None)
            try:
                result = abort_shutdown_ch1_ch2(
                    owner, getattr(self, "psu_lock", None), getattr(self, "psu_inst", None),
                    verify_output=verify_output,
                    on_session=lambda inst: setattr(self, "psu_inst", inst),
                    diagnostic=print,
                    disable_ocp=True,
                )
                results = {
                    channel: bool(outcome.get("success", outcome.get("verified_off")))
                    for channel, outcome in result.channels.items()
                }
            except Exception as exc:
                print(f"[PSU ABORT] Authoritative PSU recovery/cleanup failed ({stage}): {type(exc).__name__}: {exc}")
                results = {1: False, 2: False}
            for channel in (1, 2):
                ok = results.get(channel, False)
                _worker_diagnostic(
                    self,
                    f"PSU CH{channel} OFF {'verified' if verify_output and ok else 'command sent' if ok else 'command failed'} ({stage})",
                )
                if not ok:
                    self.log_signal.emit(
                        f"PSU CH{channel} OFF {'could not be verified' if verify_output else 'command failed'}.",
                        True,
                    )
            self._abort_psu_off_results = results
            return len(results) == 2 and all(results.values())

        # Preserve the legacy verify-only mode for callers that explicitly
        # request it; abort and normal cleanup always issue targeted OFF.
        results = {}
        def shutdown(inst):
            for channel in (1, 2):
                ok = False
                try:
                    if command_off:
                        inst.write(f":OUTP CH{channel},OFF")
                        time.sleep(0.05)
                    if verify_output:
                        state = inst.query(f":OUTP? CH{channel}").strip().upper()
                    if verify_output and not command_off and state not in ("0", "OFF"):
                        inst.write(f":OUTP CH{channel},OFF")
                        time.sleep(0.05)
                        state = inst.query(f":OUTP? CH{channel}").strip().upper()
                    ok = (state in ("0", "OFF")) if verify_output else bool(command_off)
                except Exception as exc:
                    print(f"[ABORT] CH{channel} OFF command{'/readback' if verify_output else ''} failed ({stage}): {exc}")
                results[channel] = ok
        try:
            self._psu_transaction(shutdown)
        except Exception as exc:
            print(f"[ABORT] Authoritative PSU transaction failed ({stage}): {exc}")
            results.update({ch: False for ch in (1, 2) if ch not in results})
        for channel in (1, 2):
            ok = results.get(channel, False)
            _worker_diagnostic(self,
                f"PSU CH{channel} OFF {'verified' if verify_output and ok else 'command sent' if ok else 'command failed'} ({stage})")
            if not ok:
                self.log_signal.emit(
                    f"PSU CH{channel} OFF {'could not be verified' if verify_output else 'command failed'}.", True
                )
        self._abort_psu_off_results = results
        return all(results.values())

    def _shutdown_reconnect_outputs(self, context: str) -> bool:
        if getattr(self, "_exit_pending", False) and getattr(self, "_exit_action", None) == "back":
            return True
        if (self.abort_event.is_set()
                or getattr(self, "_psu_shutdown_in_progress", False)):
            return self._abort_shutdown_psu_ch1_ch2("reconnect cancelled by abort")
        return self._safe_shutdown_all_psu_channels(context=context)

    def _wait_for_reconnect_ack(self) -> bool:
        """Wait for operator acknowledgement without trapping an active abort."""
        while not self._reconnect_event.wait(0.1):
            if (self.abort_event.is_set()
                    or getattr(self, "_psu_shutdown_in_progress", False)
                    or not self.test_running):
                return False
            deadline = getattr(self, "_reconnect_deadline", None)
            if deadline is not None and time.monotonic() >= deadline:
                self.abort_event.set()
                self._skip_relay_reset_on_abort = True
                self._psu_ready_event.set()
                self.log_signal.emit("[PSU RECONNECT] Recovery deadline expired; aborting safely.", True)
                return False
        return not self.abort_event.is_set()

    def _request_instrument_retry(self, instrument: str, reason: str) -> bool:
        """Ask for another device-specific recovery attempt without blocking Qt."""
        self._reconnect_event.clear()
        choice = {"retry": False}
        if instrument == "PSU":
            title = "PSU Disconnected"
            message = (
                "Automatic recovery was unsuccessful. Check that the PSU is powered ON, "
                "the USB cable is secure at both ends, and Windows recognizes its USBTMC connection.\n\n"
                "Retry Connection repeats the existing PSU recovery. Abort Test / Close stops the test."
            )
        else:
            title = f"{instrument} Connection Lost"
            message = f"{instrument} recovery failed.\n\nRecovery failure reason: {reason}"
        self._queue_popup(
            title, message, None, "retry_abort", None,
            callback=lambda result, popup: (
                choice.__setitem__("retry", result == 1),
                self._reconnect_event.set(),
            ),
        )
        if not self._wait_for_reconnect_ack():
            return False
        return choice["retry"] and not self.abort_event.is_set()

    def _reconnect_should_abort(self, my_generation: int) -> bool:
        return (
            self.abort_event.is_set()
            or getattr(self, "_psu_shutdown_in_progress", False)
            or getattr(self, "_disconnect_in_progress", False)
            or not self.test_running
            or my_generation != self._reconnect_generation
        )
    def _turn_off_psu_channels(self, channels, context: str = ""):
        """
        Turn off the given PSU channels using the EXISTING self.psu_inst
        (the same handle opened in start_test / reconnect — never re-opened here).
        Logs per-channel failures instead of swallowing them.
        """
        if not self.psu_inst:
            self.log_signal.emit(
                f"⚠ PSU OFF skipped{f' ({context})' if context else ''}: no active PSU handle",
                True
            )
            return False

        channels = tuple(channels)
        results = {}
        for ch in channels:
            try:
                results[ch] = self._ensure_psu_channel_off(ch)
            except Exception as e:
                results[ch] = False
                _worker_diagnostic(self, f"Failed to verify CH{ch} OFF: {type(e).__name__}: {e}")
                self.log_signal.emit(f"PSU CH{ch} OFF failed. See terminal diagnostics.", True)
        all_ok = all(results.get(ch, False) for ch in channels)

        if all_ok:
            for ch in channels:
                _psu_terminal_log(f"CH{ch} OUTPUT OFF")
        else:
            self.log_signal.emit(
                f"⚠ PSU OFF completed with errors{f' ({context})' if context else ''} — verify hardware manually",
                True
            )
        return all_ok

    def set_channel_current_with_ocp(self, channel: int, current: float, margin: float = 0.2):
        ocp_level = round(current + margin, 3)
        self.psu_send_command(f"INST:NSEL {channel}")
        self.psu_send_command(f"SOUR{channel}:CURR {current}")
        self.psu_send_command(f"SOUR{channel}:CURR:PROT {ocp_level}")
        self.psu_send_command(f"SOUR{channel}:CURR:PROT:STAT ON")
        self.channel_ocp_limits[channel] = ocp_level
        self._ocp_tripped_channels.discard(channel)

    def _finish_recovered_relay_operation(self) -> bool:
        """Restore CH1, if previously enabled, after the interrupted relay ACK."""
        if not getattr(self, "_relay_recovery_pending_current_command", False):
            return True
        self._relay_recovery_pending_current_command = False
        restore_ch1 = bool(getattr(self, "_pending_ch1_restore_after_relay", False))
        saved_ch1_version = getattr(self, "_pending_ch1_intent_version", None)
        self._pending_ch1_restore_after_relay = False
        self._pending_ch1_intent_version = None
        if self.abort_event.is_set():
            return False
        self._relay_recovery_snapshot_required = False
        if (saved_ch1_version is not None
                and saved_ch1_version != getattr(self, "_ch1_intent_version", saved_ch1_version)):
            restore_ch1 = False
            self.log_signal.emit(
                "[RELAY RECOVERY] CH1 restoration skipped: an intentional OFF occurred after the snapshot.",
                False,
            )
        if not restore_ch1:
            self.log_signal.emit("[PSU RECONNECT] CH1 remains OFF by prior state.", False)
            return True

        try:
            def restore(inst):
                if self.abort_event.is_set():
                    raise RuntimeError("Abort requested before CH1 restoration")
                inst.write("SOUR1:VOLT 28.0")
                inst.write("SOUR1:CURR 2.6")
                inst.write("SOUR1:CURR:PROT 2.8")
                inst.write("SOUR1:CURR:PROT:STAT ON")
                inst.write("SOUR1:CURR:PROT:CLE")
                inst.write(":OUTP CH1,ON")
                state = str(inst.query(":OUTP? CH1")).strip().upper()
                if state not in ("1", "ON"):
                    raise RuntimeError(f"CH1 ON was not confirmed (readback={state!r})")
            self._psu_transaction(restore)
            self._ch1_output_enabled = True
            self.voltage_stop_event.clear()
            self.start_voltage_monitoring()
            self.log_signal.emit("[PSU RECONNECT] CH1 restored ON after relay acknowledgement.", False)
            return True
        except Exception as exc:
            self._ch1_output_enabled = False
            self._skip_relay_reset_on_abort = True
            self.abort_event.set()
            self._psu_ready_event.set()
            _worker_diagnostic(
                self,
                f"CH1 restoration after relay acknowledgement failed: {type(exc).__name__}: {exc}",
            )
            self.log_signal.emit(
                "[PSU RECONNECT] CH1 restoration failed after relay acknowledgement. "
                "Technical details are in the terminal log.", True,
            )
            return False
        print(f"Ch{channel} OCP armed at {ocp_level}A (set {current}A + {margin}A margin)")
        
    def debug_active_channel(self, tag: str):
        try:
            ch = self.psu_send_command("INST:NSEL?")
            volt = self.psu_send_command("SOUR:VOLT?")
            meas = self.psu_send_command("MEAS:VOLT?")
            print(f"[{tag}] ACTIVE_CH={ch}, SET_VOLT={volt}, MEAS_VOLT={meas}")
        except Exception as e:
            print(f"[{tag}] DEBUG ERROR:", e)

    def _configure_and_enable_psu_channel(self, channel: int, voltage: float, current: float):
        """Select, configure, protect and enable one output atomically."""
        ocp_level = round(current + 0.2, 3)

        self.psu_send_command("*CLS")
        self.psu_send_command(f"INST:NSEL {channel}")
        self.psu_send_command(f"SOUR{channel}:VOLT {voltage:.1f}")
        if channel == 1 and float(voltage) == 28.0:
            message = "Power Supply set to 28V, CH1"
            _psu_terminal_log(message)
            self.log_signal.emit(message, False)
        self.psu_send_command(f"SOUR{channel}:CURR {current}")
        self.psu_send_command(f"SOUR{channel}:CURR:PROT {ocp_level}")
        self.psu_send_command(f"SOUR{channel}:CURR:PROT:STAT ON")
        self.psu_send_command(f"OUTP CH{channel},ON")
        if channel == 1 and float(voltage) == 28.0:
            message = "CH1 OUTPUT ON"
            _psu_terminal_log(message)
            self.log_signal.emit(message, False)
        if channel == 1:
            self._ch1_output_enabled = True
        self.channel_ocp_limits[channel] = ocp_level
        self._ocp_tripped_channels.discard(channel)

    def worker_channel_1(self):
        self._configure_and_enable_psu_channel(1, 28.0, 2.6)
        time.sleep(0.5)
        self.start_voltage_monitoring()
        self.current_channel = 1
        self.operator_event.clear()
        time.sleep(2)

    def worker_ch2_28v(self):
        self._configure_and_enable_psu_channel(2, 28.0, 2.0)
        _psu_terminal_log("Power Supply set to 28V, CH2")
        time.sleep(0.5)
        self.start_voltage_monitoring()
        self.current_channel = 2
        _psu_terminal_log("CH2 OUTPUT ON")

    def worker_ch2_12v(self):
        self._configure_and_enable_psu_channel(2, 12.0, 2.0)
        _psu_terminal_log("Power Supply set to 12V, CH2")
        time.sleep(0.5)
        self.start_voltage_monitoring()
        self.current_channel = 2
        _psu_terminal_log("CH2 OUTPUT ON")

    def worker_ch3_5v(self):
        self._configure_and_enable_psu_channel(3, 5.0, 1.0)
        _psu_terminal_log("Power Supply set to 5V, CH3")
        time.sleep(0.5)
        self.start_voltage_monitoring()
        self.current_channel = 3
        _psu_terminal_log("CH3 OUTPUT ON")

    def channel_2_off(self):
        try:
            if not self._ensure_psu_channel_off(2):
                raise RuntimeError("CH2 OFF was not verified")
            time.sleep(0.5)
            _psu_terminal_log("CH2 OUTPUT OFF")
        except Exception as e:
            _worker_diagnostic(self, f"Failed to turn off Channel 2: {type(e).__name__}: {e}")
            self.log_signal.emit("PSU CH2 OFF failed. See terminal diagnostics.", True)

    def worker_ch2_5v(self):
        self._configure_and_enable_psu_channel(2, 5.0, 2.0)
        _psu_terminal_log("Power Supply set to 5V, CH2")
        time.sleep(0.5)
        self.start_voltage_monitoring()
        self.current_channel = 2
        _psu_terminal_log("CH2 OUTPUT ON")

    def select_psu_channel(self, channel: int) -> bool:
        if channel not in [1, 2]:
            self.log_signal.emit(
                f"ERROR: Invalid channel {channel}. Only Ch1 and Ch2 supported",
                True
            )
            return False

        self.current_channel = channel
        _psu_terminal_log(f"Channel {channel} selected (LOGICAL ONLY)")
        return True


    def set_psu_voltage(self, voltage: float, channel: int) -> bool:
        """
        Set output voltage for specified channel.
        
        SCPI Command: SOUR:VOLT {voltage} (DP832 Datasheet §4.4)
        
        Args:
            voltage: Voltage value in volts (0-32V range for DP832)
            channel: Channel number (1 or 2)
        
        Returns:
            True if successful, False otherwise
        """
        
        try:
            time.sleep(0.1)
            command = PSUCommands.VOLTAGE_SET.format(voltage)
            self.psu_send_command(f"INST:NSEL {channel}")
            self.psu_send_command(f"SOUR{channel}:VOLT {voltage}")
            actual = float(self.psu_send_command(f"SOUR{channel}:VOLT?"))
            if abs(actual - float(voltage)) > max(1e-6, abs(float(voltage)) * 1e-6):
                raise RuntimeError("PSU voltage setpoint did not verify")
            _psu_terminal_log(f"Power Supply set to {voltage:g}V, CH{channel}")
            return True
        except Exception as e:
            _psu_terminal_log(f"Failed to set CH{channel} voltage to {voltage}V: {type(e).__name__}: {e}")
            self.log_signal.emit(f"Power Supply CH{channel} voltage setting failed. See terminal diagnostics.", True)
            return False

    def set_psu_current(self, current: float, channel: int) -> bool:
        """
        Set current limit for specified channel.
        
        SCPI Command: SOUR:CURR {current} (DP832 Datasheet §4.4)
        
        Args:
            current: Current limit in amperes (0-5.1A range for DP832)
            channel: Channel number (1 or 2)
        
        Returns:
            True if successful, False otherwise
        """
        
        try:
            time.sleep(0.1)
            command = PSUCommands.CURRENT_SET.format(current)
            self.psu_send_command(f"INST:NSEL {channel}")
            self.psu_send_command(f"SOUR{channel}:CURR {current}")
            actual = float(self.psu_send_command(f"SOUR{channel}:CURR?"))
            if abs(actual - float(current)) > max(1e-6, abs(float(current)) * 1e-6):
                raise RuntimeError("PSU current setpoint did not verify")
            _psu_terminal_log(f"CH{channel} current limit set to {current}A (SOUR:CURR {current})")
            return True
        except Exception as e:
            _psu_terminal_log(f"Failed to set CH{channel} current limit to {current}A: {type(e).__name__}: {e}")
            self.log_signal.emit(f"Power Supply CH{channel} current limit setting failed. See terminal diagnostics.", True)
            return False

    def turn_on_psu_output(self, channel: int) -> bool:
        # ── Guard against abort/disconnect racing with an in-flight test step ──
        if (self.abort_event.is_set() or getattr(self, "_psu_shutdown_in_progress", False)
                or getattr(self, "_disconnect_in_progress", False) or getattr(self, "_psu_error_handled", False)):
            return False
        try:
            time.sleep(0.1)
            if self.abort_event.is_set() or getattr(self, "_psu_shutdown_in_progress", False):
                return False
            self.psu_send_command("*CLS")
            self.psu_send_command(f"INST:NSEL {channel}")
            self.psu_send_command(f"OUTP CH{channel},ON")


            # FORCE channel context ONCE
            # self.psu_send_command(f"INST:NSEL {channel}")

            # # Enable output
            # self.psu_send_command(PSUCommands.OUTPUT_ON)

            _psu_terminal_log(f"CH{channel} OUTPUT ON")
            return True
        except Exception as e:
            _psu_terminal_log(f"Failed to turn CH{channel} output ON: {type(e).__name__}: {e}")
            self.log_signal.emit(f"PSU CH{channel} output ON failed. See terminal diagnostics.", True)
            return False


    def turn_off_psu_output(self, channel: int) -> bool:
        """
        Disable output for specified channel.
        
        SCPI Command: OUTP OFF (DP832 Datasheet §4.3)
        
        Args:
            channel: Channel number (1 or 2)
        
        Returns:
            True if successful, False otherwise
        """
        
        try:
            time.sleep(0.1)
            if getattr(self, "_psu_shutdown_in_progress", False) or getattr(self, "_disconnect_in_progress", False):
                return False
            if not self._ensure_psu_channel_off(channel):
                raise RuntimeError(f"CH{channel} OFF was not verified")

            _psu_terminal_log(f"CH{channel} OUTPUT OFF")
            self.voltage_value = 0.0
            self.current_value = 0.0
            self.update_voltage_label()
            return True
        except Exception as e:
            _psu_terminal_log(f"Failed to turn CH{channel} output OFF: {type(e).__name__}: {e}")
            self.log_signal.emit(f"PSU CH{channel} output OFF failed. See terminal diagnostics.", True)
            return False

    def on_voltage_update(self, voltage: float, current: float):
        self.voltage_value = voltage
        self.current_value = current
        self.update_voltage_label()

        ch = self.current_channel
        if ch and ch in self.channel_ocp_limits:
            limit = self.channel_ocp_limits[ch]
            if current >= limit and ch not in self._ocp_tripped_channels:
                self._ocp_tripped_channels.add(ch)
                self._handle_ocp_trip(ch, current, limit)

    def _handle_ocp_trip(self, channel: int, measured: float, limit: float):
        import traceback
        self.log_signal.emit(
            f"❌ OCP TRIP on Ch{channel}: {measured:.2f}A ≥ limit {limit:.2f}A — turning output OFF "
            f"(armed limits at trip time: {self.channel_ocp_limits})",
            True
        )
        print(f"[OCP TRIP] Ch{channel} stack:\n{''.join(traceback.format_stack(limit=8))}")
        try:
            self.turn_off_psu_output(channel)
        except Exception as e:
            _worker_diagnostic(self, f"Failed to turn off CH{channel} after OCP trip: {type(e).__name__}: {e}")
            self.log_signal.emit(f"PSU CH{channel} shutdown after overcurrent could not be verified.", True)

        self.abort_event.set()
        cancel_inspection = getattr(self, "_cancel_inspection_pause", None)
        if cancel_inspection:
            cancel_inspection()

        self._queue_popup(
            "⚠ High Current Detected",
            f"Channel {channel} exceeded its safe current limit.\n\n"
            f"Measured: {measured:.2f} A\n"
            f"Limit: {limit:.2f} A\n\n"
            f"Output has been turned OFF automatically.\n"
            f"Please check wiring/load for a short circuit before continuing.",
            None,
            "ok",
            None,
        )

    def _reset_ui_after_abort(self):
        self.unlock_configuration()
        self.lock_btn.setEnabled(True)
        self.start_btn.setEnabled(True)

    def update_voltage_label(self):
        self.voltage_label_refresh_signal.emit()   # safe from any thread

    def _update_voltage_label_gui(self):
        """Update top-right voltage/current label with live readings"""
        channel_str = f"CH{self.current_channel}" if self.current_channel else "PSU"
        self.voltage_label.setText(
            f"Power Supply: {channel_str} → {self.voltage_value:.2f} V | {self.current_value:.2f} A"
        )
        # Keep combo in sync when automation changes current_channel
        if self.current_channel and hasattr(self, "channel_select_combo"):
            combo_index = self.current_channel - 1
            if self.channel_select_combo.currentIndex() != combo_index:
                self.channel_select_combo.blockSignals(True)
                self.channel_select_combo.setCurrentIndex(combo_index)
                self.channel_select_combo.blockSignals(False)

    def _on_display_channel_changed(self, index: int):
        channel = index + 1
        self.current_channel = channel
        self.update_voltage_label()

        if not self.psu_inst:
            self.log_signal.emit(f"Display channel → CH{channel} (PSU not connected yet)", False)
            return

        if (self.voltage_monitor_thread is not None
                and self.voltage_monitor_thread.isRunning()):
            self.voltage_monitor_thread.set_channel(channel)   # ← live swap, no restart
            self.log_signal.emit(f"Display channel switched → CH{channel}", False)
            return

        # fallback: monitor wasn't running, start fresh
        self.stop_voltage_monitoring()
        time.sleep(0.1)
        self.start_voltage_monitoring()
        self.log_signal.emit(f"Display channel → CH{channel} (monitoring not active)", False)
    
    # REPLACE TO:
    def show_operator_popup(self, title, message, image_path=None,
                        buttons="ok", timer_seconds=None,
                        rich_html=False, image_size=420):
        if getattr(self, "_disconnect_in_progress", False) or self.abort_event.is_set():
            return
        self._last_operator_popup_closed = False

        def _callback(result, popup):
            try:
                res, operator = popup.get_result()
            except RuntimeError:
                # Popup's underlying Qt widget was already destroyed
                # (e.g. force-closed by an Abort that landed mid-popup).
                self.operator_event.set()
                return

            self.last_test_result = res
            self.last_operator_response = operator
            if operator == "CLOSE":
                self._last_operator_popup_closed = True
                self.last_test_result = "FAIL"
                self.last_operator_response = "NO"
                self.log_signal.emit("Operator clicked Close", True)
                self.operator_event.set()
                return
            if buttons == "yes_no":
                if result == QDialog.Accepted:
                    self.operator_event.set()
                else:
                    self.log_signal.emit("Operator clicked NO, continuing test...", True)
                    self.operator_event.set()
            else:
                # PSU-reconnect popups never arrive here — _background_reconnect
                # queues its popups directly via _queue_popup() with its own
                # dedicated callback that sets _reconnect_event. Any popup that
                # reaches this handler is a normal test-flow "ok" popup and must
                # always release operator_event.
                self.operator_event.set()

        if rich_html:
            popup = OperatorInfoPopup(
                title=title, message=message, image_path=image_path,
                buttons=buttons, timer_seconds=timer_seconds,
                rich_html=True, image_size=image_size, parent=self   # ← add image_size
            )
            self.active_popup = popup
            popup.finished.connect(lambda result: _callback(result, popup))
            popup.setWindowModality(Qt.NonModal)
            popup.setWindowFlags(popup.windowFlags() | Qt.WindowStaysOnTopHint)
            popup.show()
            return

        self._queue_popup(title, message, image_path, buttons, timer_seconds,
                        callback=_callback)

    def _show_dbra_monitor_popup(self, title, message, image_path, ready_state):
        try:
            previous_popup = getattr(self, "active_popup", None)
            self.show_operator_popup(
                title, message, image_path, "ok", None, rich_html=True,
            )
            popup = getattr(self, "active_popup", None)
            if (popup is not None and popup is not previous_popup
                    and getattr(popup, "dynamic_label", None) is not None):
                ready_state["popup_ready"] = True
            else:
                ready_state["error"] = "The DBRA popup did not create its dynamic value label."
        except Exception as exc:
            ready_state["error"] = f"{type(exc).__name__}: {exc}"
            print(f"[DBRA] Popup initialization failed: {ready_state['error']}")
        finally:
            ready_state["event"].set()

    @pyqtSlot(float)
    def _update_dbra_popup_value(self, value):
        color = "red" if value > -40 else "green"
        self.update_popup_signal.emit(
            f"<span style='color:{color}'>DBRA value: {value:.2f} dBrA</span>"
        )

    def show_operator_popup_rich_sized(self, title, message, image_path=None,
                                       buttons="ok", timer_seconds=None,
                                       rich_html=False, image_size=420):
        """Qt bound slot for rich popup requests emitted by hardware workers."""
        self.show_operator_popup(
            title, message, image_path, buttons, timer_seconds,
            rich_html, image_size,
        )
        
    def check_abort(self):
        if self.abort_event.is_set():
            raise Exception("TEST_ABORTED_BY_USER")
        self.inspection_checkpoint()
        relay_ready = getattr(self, "_relay_ready_event", None)
        if relay_ready is not None and not relay_ready.is_set():
            self.log_signal.emit("Test paused while relay recovery awaits operator input.", False)
            while not relay_ready.wait(timeout=0.2):
                if self.abort_event.is_set():
                    raise Exception("TEST_ABORTED_BY_USER")
            if self.abort_event.is_set():
                raise Exception("TEST_ABORTED_BY_USER")
        # ── Block ALL test code while the Abort confirmation popup is up ────
        if not self._abort_pending_event.is_set():
            self._abort_pending_event.wait(timeout=60)
            if self.abort_event.is_set():
                raise Exception("TEST_ABORTED_BY_USER")
        # ── Block ALL test code while PSU reconnect is in progress ──────────
        if not self._psu_ready_event.is_set():
            self.log_signal.emit("⏸ Test paused — waiting for PSU to reconnect...", False)
            deadline = time.monotonic() + 300
            while not self._psu_ready_event.wait(timeout=0.2):
                if self.abort_event.is_set():
                    raise Exception("TEST_ABORTED_BY_USER")
                if time.monotonic() >= deadline:
                    self.abort_event.set()
                    self._psu_ready_event.set()
                    raise Exception("PSU recovery timed out")
            if self.abort_event.is_set():
                raise Exception("TEST_ABORTED_BY_USER")
            self.log_signal.emit("▶ PSU ready — test resuming.", False)


    # ========================================================================
    # RUN PSU AUTOMATION SEQUENCE
    # ========================================================================
    def run_psu_automation_no_jbox(self):
        try:
            self._setup_psu_remote()
            self._power_on_norm()
            self._connect_norm_relays()
            self._run_norm_tests()
            self._operator_gate_stby()
            self._setup_stby_switches()
            self._power_on_norm()
            self._connect_stby_relays()
            self._run_stby_tests()
            self._teardown_no_jb()
        except TestAbortRequested:
            print("[FULL TEST] Expected abort caught by worker; cleanup remains owned by abort workflow")
            self.log_signal.emit("Test aborted cleanly.", False)
        except Exception as e:
            import traceback
            err_str = str(e)
            if "TEST_ABORTED_BY_USER" in err_str or self.abort_event.is_set():
                print("[FULL TEST] Expected cancellation caught by worker")
                self.log_signal.emit("Test aborted cleanly.", False)
                return
            full_trace = traceback.format_exc()
            print(f"[FULL TRACEBACK]\n{full_trace}")
            if not getattr(self, "_psu_error_handled", False):
                _worker_diagnostic(self, f"PSU automation failed: {full_trace}")
                self.log_signal.emit("PSU automation failed. See terminal diagnostics.", True)
                self.show_popup_signal.emit(
                    "⚠ Unexpected Error",
                    "An unexpected error occurred during the test.\n\n"
                    "Detailed diagnostics are available in the terminal output.\n\n"
                    "Please contact the administrator, or check the Help "
                    "section on the Login screen for assistance.",
                    None,
                    "ok",
                    None,
                )
    def run_psu_automation(self):
        """
        Router:
        - No Junction Box → existing flow
        - Junction Box (ALH4) → separate flow
        """
        self.inspection_checkpoint()
        if self.is_junction_box_mode():
            return self.run_psu_automation_with_jbox()
        return self.run_psu_automation_no_jbox()

    def run_psu_automation_with_jbox(self):
        try:
            self.check_abort()
            crash_event("JNBX_SEQUENCE_STARTED", screen=self, mode="Junction Box",
                        registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))
            self.log_signal.emit("Live voltage monitoring enabled", False)
            self.log_signal.emit("========== PSU AUTOMATION STARTING ==========", False)
            time.sleep(1)
            self.check_abort()

            jb_seq.run_norm(self)   # already imported at top of full_test_screen.py

            remove_apx_recovery_hooks()
            remove_relay_hooks()
            time.sleep(0.5)
            self.log_signal.emit("========== ALL JUNCTION BOX TESTS COMPLETED ==========", False)
            self.inspection_checkpoint()
            self.completion_signal.emit()

        except Exception as e:
            err_str = str(e)
            if "TEST_ABORTED_BY_USER" not in err_str and "PSU communication" not in err_str:
                _worker_diagnostic(self, f"Junction Box PSU automation failed: {traceback.format_exc()}")
                self.log_signal.emit("Junction Box test failed. See terminal diagnostics.", True)
                self.show_popup_signal.emit(
                    "⚠ Unexpected Error",
                    "An unexpected error occurred during the test.\n\n"
                    "Detailed diagnostics are available in the terminal output.\n\n"
                    "Please contact the administrator, or check the Help "
                    "section on the Login screen for assistance.",
                    None,
                    "ok",
                    None,
                )
    # ── Stage 1 ───────────────────────────────────────────────────────────────────

    def _setup_psu_remote(self):
        self.test_running = True
        self._safe_set_remote()
        time.sleep(0.2)
        self.psu_send_command("INST:NSEL 1")
        time.sleep(0.1)
        self.freeze_psu_front_panel()
        time.sleep(0.2)

    # ── Stage 2 ───────────────────────────────────────────────────────────────────

    def _power_on_norm(self):
        self.worker_channel_1()
        time.sleep(2)

    # ── Stage 3 ───────────────────────────────────────────────────────────────────

    def _connect_norm_relays(self):
        # 🛑 PAUSE POINT
        self.check_abort()
        self.operator_event.clear()
        self.show_popup_signal.emit(
            "⚠ Operator Action Required",
            "• Set STBY/NORMAL switch to NORMAL.\n",
            RESOURCES_DIR / "normal.jpeg","ok",None
        )

        # ⏸ WAIT until operator clicks OK
        self.operator_event.wait()
        time.sleep(0.5)
        self.check_abort()
        self.log_signal.emit(
            "Connecting audio analyser input mic controller (J13) and phones connector (J15)", False
        )

        if STM32RelayController.send_with_retry(STM32RelayController.set_j13_on):
            self.log_signal.emit("J13 successfully connected", False);  time.sleep(0.5)
            if STM32RelayController.send_with_retry(STM32RelayController.set_j15_on):
                self.log_signal.emit("J15 successfully connected", False); time.sleep(0.5)
            else:
                self.log_signal.emit("ERROR: Failed to connect J15", True)
        else:
            self.log_signal.emit("ERROR: Failed to connect J13/J15", True)

        time.sleep(0.5)
        self.check_abort()

        self.log_signal.emit("Connecting audio analyser generator output (J27)", False)

        if STM32RelayController.send_with_retry(STM32RelayController.set_j27_on):
            self.log_signal.emit("J27 successfully connected", False); time.sleep(0.5)
        else:
            self.log_signal.emit("ERROR: Failed to connect J27", True)

        time.sleep(0.5)
        self.check_abort()

        generator_control(self, level="750.0 uVrms", frequency=1000)

        self.log_signal.emit("Setting Switch S24 (NORM) to UP position", False)

        if STM32RelayController.send_with_retry(STM32RelayController.set_s24_on):
            self.log_signal.emit("S24 successfully set to UP position", False); time.sleep(0.5)
        else:
            self.log_signal.emit("ERROR: Failed to set S24 to UP position", True)

        time.sleep(0.5)
        self.check_abort()
        
        
        self.log_signal.emit("========== INITIALIZATION COMPLETE ==========", False)

    # ── Stage 4 ───────────────────────────────────────────────────────────────────

    def _run_norm_tests(self):
        self.check_abort()
        for run_test in (microphone_audio.run_norm, phones_audio.run, mic_limiter.run,
                         vos_delay.run_norm, voltage_measurement.run_norm,
                         resistance_measurement.run_norm, transient.run, lighting_test.run_norm):
            self.inspection_checkpoint()
            run_test(self)
            time.sleep(0.5)
            self.check_abort()
            self.inspection_checkpoint()
        self.log_signal.emit("==========All TESTS COMPLETED IN NORMAL MODE==========", False)
        time.sleep(2)

    # ── Stage 5 ───────────────────────────────────────────────────────────────────

    def _operator_gate_stby(self):
        self.operator_event.clear()

        # AFTER
        from dialogs.calibration_popup import MODEL_IMAGES  # already imported at top — add if missing

        _model_img = MODEL_IMAGES.get(self.alhx_combo.currentText().strip(), "sb.png")
        self.check_abort()
        self.show_popup_signal.emit(
            "⚠ Operator Setup Required",
            "• Turn the ICS knobs fully CW.\n"
            "• Set MIC Mode to HOT.\n"
            "• Turn TX SEL knobs fully CCW and to the OUT position.\n"
            "• Turn RX SEL knobs fully CCW.\n"
            "• Set STBY/NORM switch to NORM position.",
            RESOURCES_DIR / _model_img,
            "acknowledge",
            None,
        )
        self.operator_event.wait()
        time.sleep(2)

        self.log_signal.emit("========== INITIALIZATION START ==========", False)
        time.sleep(1)
        self.log_signal.emit("Switching all relays to default state", False)
        if STM32RelayController.send_with_retry(STM32RelayController.set_default_states):
            self.log_signal.emit("All relays successfully set to default states", False)
        else:
            self.log_signal.emit("ERROR: Failed to set relays to default states", True)
            raise RuntimeError(
                "Mandatory STBY relay reset failed; remaining test stages were stopped."
            )

        self.log_signal.emit("COMMENCING TESTS UNDER STBY MODE", False)

    # ── Stage 6 ───────────────────────────────────────────────────────────────────

    def _setup_stby_switches(self):
        steps = [
            ("LOCAL/REMOTE (S23) → LOCAL",
            STM32RelayController.set_s23_local, "S23 set to LOCAL"),
            ("LOAD (S31) → 600 OHM",
            STM32RelayController.set_s31_600ohm, "S31 set to 600 OHM"),
        ]
        for msg, cmd, ok_msg in steps:
            self.log_signal.emit(msg, False)
            if STM32RelayController.send_with_retry(cmd):
                self.log_signal.emit(ok_msg, False)
            else:
                self.log_signal.emit(f"ERROR: Failed — {msg}", True)
            time.sleep(0.5)
            self.check_abort()

        for placeholder in [
            "Connecting power supply connector (J58)",
            "Connecting power supply connector (J60)",
        ]:
            self.log_signal.emit(placeholder, False)
            time.sleep(0.5)
            self.check_abort()

        # Retain the existing placeholder interval without logging an
        # unexecuted voltage-setting operation.
        time.sleep(0.5)
        self.check_abort()

        self.log_signal.emit("Live voltage monitoring enabled", False)
        self.log_signal.emit("========== PSU AUTOMATION STARTING ==========", False)
        time.sleep(1)
        self.check_abort()

    # ── Stage 7 ───────────────────────────────────────────────────────────────────

    def _connect_stby_relays(self):
        self.check_abort()
        self.log_signal.emit(
            "Connecting audio analyser input mic controller (J13) and phones connector (J15)", False
        )

        if STM32RelayController.send_with_retry(STM32RelayController.set_j13_on):
            self.log_signal.emit("J13 Connected successfully", False); time.sleep(0.5)
            if STM32RelayController.send_with_retry(STM32RelayController.set_j15_on):
                self.log_signal.emit("J15 Connected successfully", False); time.sleep(0.5)
            else:
                self.log_signal.emit("ERROR: Failed to connect J15", True)
        else:
            self.log_signal.emit("ERROR: Failed to connect J13/J15", True)

        time.sleep(0.5)
        self.check_abort()

        if STM32RelayController.send_with_retry(STM32RelayController.set_s35_on):
            self.log_signal.emit("S35/SB sel successfully set to UP position", False); time.sleep(0.5)
        else:
            self.log_signal.emit("ERROR: Failed to set S35/SB sel to UP position", True)

        time.sleep(0.5)
        self.check_abort()

        generator_control(self, level="750.0 uVrms", frequency=1000)

        self.log_signal.emit("Connecting audio analyser generator output (J27)", False)

        if STM32RelayController.send_with_retry(STM32RelayController.set_j27_on):
            self.log_signal.emit("J27 Connected successfully", False); time.sleep(0.5)
        else:
            self.log_signal.emit("ERROR: Failed to connect J27", True)

        time.sleep(0.5)
        self.check_abort()

        self.log_signal.emit("Setting Switch S24 (NORM) to OFF", False)
        if STM32RelayController.send_with_retry(STM32RelayController.set_s24_off):
            self.log_signal.emit("S24 successfully set to DOWN position", False); time.sleep(0.5)
        else:
            self.log_signal.emit("ERROR: Failed to set S24 to DOWN position", True)

        time.sleep(0.5)
        self.check_abort()

        self.log_signal.emit("Setting Switch S25 (STBY) to UP position", False)
        if STM32RelayController.send_with_retry(STM32RelayController.set_s25_on):
            self.log_signal.emit("S25 successfully set to UP position", False); time.sleep(0.5)
        else:
            self.log_signal.emit("ERROR: Failed to set S25 to UP position", True)

        time.sleep(0.5)
        self.check_abort()
        
        # 🛑 PAUSE POINT
        self.operator_event.clear()
        self.show_popup_signal.emit(
            "⚠ Operator Action Required",
            "• DS12 and DS13 indicators should illuminate red.\n",
            RESOURCES_DIR / "ds_12_13.jpeg","yes_no",None
        )

        # ⏸ WAIT until operator clicks OK
        self.operator_event.wait()
        time.sleep(0.5)
        self.log_signal.emit("========== INITIALIZATION COMPLETE ==========", False)

    # ── Stage 8 ───────────────────────────────────────────────────────────────────

    def _run_stby_tests(self):
        self.check_abort()
        self.inspection_checkpoint()
        microphone_audio.run_stby(self);       time.sleep(0.5); self.check_abort(); self.inspection_checkpoint()
        # to STATION BOX PH Connector (J29) ──
        self.log_signal.emit("connecting Audio analyser input to STATION BOX PH Connector (J29)", False)

        if STM32RelayController.send_with_retry(STM32RelayController.set_j29_on):
            self.log_signal.emit("STATION BOX PH Connector J29 successfully connected", False)
            time.sleep(0.5)
        else:
            self.log_signal.emit("ERROR: Failed to connect Audio analyser input to STATION BOX PH Connector J29", True)
        self.check_abort()
        for run_test in (vos_delay.run_stby, voltage_measurement.run_stby,
                         resistance_measurement.run_stby, lighting_test.run_stby):
            self.inspection_checkpoint()
            run_test(self)
            time.sleep(0.5)
            self.check_abort()
            self.inspection_checkpoint()
        self.log_signal.emit("==========All TESTS COMPLETED IN STBY MODE==========", False)
        time.sleep(2)

    # ── Stage 9 ───────────────────────────────────────────────────────────────────

    def _teardown_no_jb(self):
        self.check_abort()
        time.sleep(2)
        self.check_abort()

        _psu_terminal_log("CH1 OUTPUT OFF")
        self.log_signal.emit("✓ PSU automation COMPLETED", False)
        remove_apx_recovery_hooks()
        remove_relay_hooks()
        self.unfreeze_psu_front_panel()
        time.sleep(0.3)
        self.inspection_checkpoint()
        self.completion_signal.emit()
                
    def abortable_sleep(self, seconds: float, step: float = 0.1):
        """
        Sleep in small chunks so Abort works instantly.
        """
        end_time = time.time() + seconds
        while time.time() < end_time:
            self.check_abort()
            time.sleep(step)
    
    # ========================================================================
    # EXISTING METHODS (REFINED)
    # ========================================================================
    def showEvent(self, event):
        super().showEvent(event)
    def _cleanup_session(self, reset_relays: bool = False):
        """
        Full, synchronous teardown of everything this screen's session owns.
        Call this instead of abort_test_internal() directly whenever the user
        is navigating away (Back button) — abort_test_internal() alone leaves
        psu_thread/init_thread running and never releases the VISA handles,
        which is what causes the next screen's PSU/DMM/scope discovery to
        hang on a resource this screen never let go of.
        """
        self.abort_event.set()
        cancel_inspection = getattr(self, "_cancel_inspection_pause", None)
        if cancel_inspection:
            cancel_inspection()
        self._psu_shutdown_in_progress = True
        self._reconnect_generation += 1
        self.operator_event.set()
        self._psu_ready_event.set()
        self._force_close_all_dialogs()

        self._stop_worker_thread(self.psu_thread, "Test thread")
        self._stop_worker_thread(self.init_thread, "Init thread")

        self.abort_test_internal(reset_relays=reset_relays)

        try:
            if self.psu_inst and self.psu_owner is None:
                with self.psu_lock:
                    self.psu_inst.close()
        except Exception:
            pass
        self.psu_inst = getattr(self.psu_owner, "psu_inst", None)

        from devices.oscilloscope_connection import release_test_oscilloscope
        release_test_oscilloscope(self)

        # never rm.close(): pyvisa's ResourceManager is process-wide and this would
        # kill the PSU/DMM/scope sessions owned by the connection screen's worker
        self.rm = None

        try:
            self.stop_voltage_monitoring()
        except Exception:
            pass

    def _stop_all_background_threads(self):
        try:
            self.stop_voltage_monitoring()
        except Exception:
            pass
        threads += [self.psu_thread, self.init_thread,
                    getattr(self, "_abort_worker", None)]
        for t in threads:
            try:
                if t is not None and t.isRunning():
                    t.wait(3000)
                    if t.isRunning():
                        _ORPHAN_THREADS.append(t)
            except RuntimeError:
                pass
        if STM32RelayController._active_screen is self:
            STM32RelayController._active_screen = None

    def on_back_clicked(self):
        if (getattr(self, "_abort_confirmation_open", False)
                or getattr(self, "_exit_pending", False)):
            return
        abort_event = getattr(self, "abort_event", None)
        if (getattr(self, "_abort_terminal", False)
                or getattr(self, "_abort_request_in_progress", False)
                or (abort_event is not None and abort_event.is_set())):
            _navigate_back_after_terminal_abort(self)
            return
        if self.test_running:
            QMessageBox.warning(
                self, "Test Running",
                "A test is currently running. Complete or abort the test to close the application.",
                QMessageBox.Ok,
            )
            return
        self._begin_pending_exit("back")

    def on_jbox_selection_changed(self, text):
        """
        Handle Junction Box selection change.
        - Enable/disable jbox fields
        - If ALH4 selected → only ALH2 allowed in station box
        """
        crash_event("JNBX_SCREEN_CREATED" if text != "No Junction Box" else "STBX_MODE_SELECTED",
                    screen=self, mode="Junction Box" if text != "No Junction Box" else "Station Box",
                    registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))

        is_no_junction_box = (text == "No Junction Box")
        self.jbox_serial.setEnabled(not is_no_junction_box)
        self.mod_jbox_combo.setEnabled(not is_no_junction_box)

        # =====================================================
        # 🔴 IF JUNCTION BOX = ALH4 → ONLY ALH2 SUPPORTED
        # =====================================================
        if text.strip().upper() == "N200 - ALH4":

            # disable all except ALH2
            for i in range(self.alhx_combo.count()):
                item_text = self.alhx_combo.itemText(i)

                if item_text == "N200 - ALH2":
                    self.alhx_combo.model().item(i).setEnabled(True)
                else:
                    self.alhx_combo.model().item(i).setEnabled(False)

            # auto-switch to ALH2 if something else selected
            if self.alhx_combo.currentText() != "N200 - ALH2":
                self.alhx_combo.setCurrentText("N200 - ALH2")

        else:
            # =====================================================
            # 🟢 NORMAL MODE → enable all station options
            # =====================================================
            for i in range(self.alhx_combo.count()):
                self.alhx_combo.model().item(i).setEnabled(True)


    def toggle_lock_configuration(self):
        """Toggle between lock and unlock configuration state"""
        if self.config_locked:
            self.unlock_configuration()
        else:
            self.lock_configuration()

    def lock_configuration(self):
        """
        Lock configuration to prevent changes.
        Disables all configuration controls.
        """
        self.config_locked = True
        self.mod_combo.setEnabled(False)
        self.alhx_combo.setEnabled(False)
        self.alhx_serial.setEnabled(False)
        self.jbox_combo.setEnabled(False)
        self.jbox_serial.setEnabled(False)
        self.mod_jbox_combo.setEnabled(False)
        self.lock_btn.setText("Unlock")
        self.lock_btn.setIcon(load_ui_icon("unlock.svg"))
        self.logger.log("Configuration locked", False)
        self.log_signal.emit("Configuration LOCKED - Ready to start test", False)

    def unlock_configuration(self):
        """
        Unlock configuration to allow changes.
        Re-enables all configuration controls.
        """
        self.config_locked = False
        self.mod_combo.setEnabled(True)
        self.alhx_combo.setEnabled(True)
        self.alhx_serial.setEnabled(True)
        self.jbox_combo.setEnabled(True)
        # Re-apply junction box dependent state
        self.on_jbox_selection_changed(self.jbox_combo.currentText())
        self.lock_btn.setText("Lock On")
        self.lock_btn.setIcon(load_ui_icon("unlock.svg"))
        self.logger.log("Configuration unlocked", False)
        self.log_signal.emit("Configuration UNLOCKED - You can now modify settings", False)

    def _ensure_startup_ch3(self):
        """Confirm CH3 is powered before Full Test's initialization relay sweep."""
        state = str(run_screen_psu_command(self, "OUTP? CH3")).strip().upper()
        if state in ("1", "ON"):
            return True
        if state not in ("0", "OFF"):
            raise RuntimeError(f"CH3 output state is unknown: {state!r}")
        run_screen_psu_command(self, "SOUR3:VOLT 5.0")
        run_screen_psu_command(self, "SOUR3:CURR 1.0")
        run_screen_psu_command(self, "OUTP CH3,ON")
        return True

    def _prepare_startup_hardware(self):
        """Discover/reuse instruments and validate relay readiness off-GUI."""
        from core import dmm_reader
        from devices.oscilloscope_connection import OscilloscopeConnection
        previous_diagnostic_mode = getattr(self, "_hardware_startup_diagnostics", False)
        self._hardware_startup_diagnostics = True
        monitor = None
        readiness_results = {}
        stage_devices = {
            "APx session validation": "APx",
            "PSU discovery": "PSU",
            "PSU setup writes": "PSU",
            "DMM session validation": "DMM",
            "Oscilloscope close/discovery": "Oscilloscope",
            "STM32 synchronization/readiness": "ISTJ Controller",
        }

        def timed(stage, operation):
            if self.abort_event.is_set():
                raise RuntimeError("Startup preparation cancelled before " + stage)
            started_at = datetime.now().astimezone().isoformat(timespec="milliseconds")
            tick = time.perf_counter()
            try:
                result = operation()
                if self.abort_event.is_set():
                    raise RuntimeError("Startup preparation cancelled after " + stage)
                if stage == "STM32 synchronization/readiness":
                    ok = result == "SYNC_CONFIRMED"
                else:
                    ok = result is not False and result is not None
                detail = f" detail={result}" if isinstance(result, str) else ("" if ok else f" result={result!r}")
            except Exception as exc:
                ended_at = datetime.now().astimezone().isoformat(timespec="milliseconds")
                print(
                    f"[STARTUP TIMING] {stage} start={started_at} end={ended_at} "
                    f"elapsed_ms={(time.perf_counter()-tick)*1000:.1f} result=FAIL "
                    f"error={type(exc).__name__}: {exc}"
                )
                device = {
                    "APx session validation": "APx",
                    "PSU discovery": "PSU",
                    "PSU setup writes": "PSU",
                    "DMM session validation": "DMM",
                    "Oscilloscope close/discovery": "Oscilloscope",
                    "STM32 synchronization/readiness": "ISTJ Controller",
                }.get(stage)
                if device:
                    self._emit_startup_hardware_status(device, False)
                raise
            ended_at = datetime.now().astimezone().isoformat(timespec="milliseconds")
            print(
                f"[STARTUP TIMING] {stage} start={started_at} end={ended_at} "
                f"elapsed_ms={(time.perf_counter()-tick)*1000:.1f} "
                f"result={'OK' if ok else 'FAIL'}{detail}"
            )
            device = {
                "APx session validation": "APx",
                "PSU discovery": "PSU",
                "PSU setup writes": "PSU",
                "DMM session validation": "DMM",
                "Oscilloscope close/discovery": "Oscilloscope",
                "STM32 synchronization/readiness": "ISTJ Controller",
            }.get(stage)
            if device:
                self._emit_startup_hardware_status(device, ok)
            return result

        def attempt(stage, operation):
            try:
                result = timed(stage, operation)
                if stage == "STM32 synchronization/readiness":
                    ok = result == "SYNC_CONFIRMED"
                else:
                    ok = result is not False and result is not None
                readiness_results[stage_devices[stage]] = bool(ok)
                return result
            except Exception as exc:
                if self.abort_event.is_set():
                    raise
                readiness_results[stage_devices[stage]] = False
                print(f"[STARTUP] {stage} failed: {type(exc).__name__}: {exc}")
                return False

        try:
            self._startup_hardware_status = {}
            if self.abort_event.is_set():
                return False, "Startup preparation cancelled."
            if self.abort_event.is_set():
                return False, "Startup preparation cancelled."

            monitor = self.voltage_monitor_thread
            self.voltage_stop_event.set()
            if monitor is not None:
                monitor.stop()
                if not monitor.wait(3000):
                    return False, "Voltage monitor did not stop before startup."
            self.voltage_monitor_thread = None
            self.voltage_value = self.current_value = 0.0
            self.voltage_label_refresh_signal.emit()

            from devices.apx_analyzer import validate_registered_apx_session
            apx_ok = attempt(
                "APx session validation",
                lambda: validate_registered_apx_session(
                    getattr(self, "instrument_registry", None)
                )[0],
            )

            def discover_psu():
                from psu.psu_transactions import validate_or_recover_psu_session
                owner = getattr(self, "psu_owner", None)
                if owner is not None:
                    # Borrow the connection screen's registered handle. On a
                    # transport failure, keep it published while a targeted
                    # candidate is independently identity-validated.
                    handle = getattr(owner, "psu_inst", None)
                    if handle is None:
                        return False
                    manager = getattr(owner, "resource_managers", {}).get("psu") or self.rm
                    self.psu_inst = validate_or_recover_psu_session(
                        owner, self.psu_lock, handle, resource_manager=manager,
                    )
                    return self.psu_inst
                if self.psu_inst:
                    self.psu_inst = validate_or_recover_psu_session(
                        None, self.psu_lock, self.psu_inst,
                        resource_manager=self.rm,
                    )
                    return self.psu_inst
                # Discovery is left to Connection Screen; do not open a new
                # VISA session from the test precheck.
                return False

            psu = attempt("PSU discovery", discover_psu)

            timed(
                "DMM reset (conditional)",
                lambda: "skipped; preserve the shared DMM handle",
            )
            dmm_ok = attempt(
                "DMM session validation",
                lambda: dmm_reader.validate_dmm_for_startup(self),
            )

            def connect_scope():
                from devices.oscilloscope_connection import validate_oscilloscope_for_startup
                return self.osc_conn if validate_oscilloscope_for_startup(self) else False

            scope = attempt("Oscilloscope close/discovery", connect_scope)

            def configure_psu():
                if self.abort_event.is_set():
                    return False
                inst = getattr(getattr(self, "psu_owner", None), "psu_inst", None) or self.psu_inst
                if inst is None:
                    return False
                def command(value):
                    with self.psu_lock:
                        return str(inst.query(value)).strip() if "?" in value else inst.write(value)
                command("*CLS")
                command("SYST:REM")
                command("*CLS")
                state = command("OUTP? CH3").upper()
                command("SOUR3:CURR:PROT 1.2")
                command("SOUR3:CURR:PROT:STAT ON")
                if state in ("1", "ON"):
                    return True
                if state not in ("0", "OFF"):
                    raise RuntimeError(f"CH3 output state is unknown: {state!r}")
                command("SOUR3:VOLT 5.0")
                command("SOUR3:CURR 1.0")
                command("OUTP CH3,ON")
                confirmed = command("OUTP? CH3").upper()
                if confirmed not in ("1", "ON"):
                    raise RuntimeError(f"CH3 readiness verification failed: {confirmed!r}")
                return True

            psu_setup = (
                attempt("PSU setup writes", configure_psu) if psu else False
            )
            def synchronize_istj():
                try:
                    return STM32RelayController.prepare_and_sync(
                        max_attempts=10, delay=1.0, screen=None,
                        abort_event=self.abort_event,
                    )
                except Exception:
                    STM32RelayController._last_sync_error = "ISTJ synchronization failed."
                    return "CONTROLLER_UNAVAILABLE"

            sync_status = (
                attempt("STM32 synchronization/readiness", synchronize_istj)
                if psu_setup else None
            )
            failed_devices = [
                device for device, connected in readiness_results.items() if not connected
            ]
            if failed_devices:
                return False, "Startup readiness failed for: " + ", ".join(failed_devices) + "."
            if self.abort_event.is_set():
                return False, "Startup preparation cancelled before initialization."
            return True, ""
        except Exception as exc:
            print(f"[STARTUP] Hardware preparation failed: {type(exc).__name__}: {exc}")
            return False, f"Startup hardware preparation failed: {type(exc).__name__}: {exc}"
        finally:
            self._hardware_startup_diagnostics = previous_diagnostic_mode

    def _emit_startup_hardware_status(self, device: str, connected: bool):
        """Emit one clean status when a startup device state changes."""
        states = getattr(self, "_startup_hardware_status", None)
        if states is None:
            states = self._startup_hardware_status = {}
        if states.get(device) is connected:
            return
        states[device] = connected
        status = {
            ("PSU", True): "PSU Connected",
            ("PSU", False): "PSU Connection Failed",
            ("DMM", True): "DMM Connected",
            ("DMM", False): "DMM Connection Failed",
            ("Oscilloscope", True): "Oscilloscope Connected",
            ("Oscilloscope", False): "Oscilloscope Connection Failed",
            ("APx", True): "APx Connected",
            ("APx", False): "APx Initialization Failed",
            ("ISTJ Controller", True): "Microcontroller Connected ✓",
            ("ISTJ Controller", False): "Microcontroller connection failed. Test was not started.",
        }[(device, bool(connected))]
        if device == "APx":
            print(f"[{datetime.now().strftime('%H:%M:%S')}] {status}")
            if connected:
                return
        self.log_signal.emit(status, not connected)

    def _bind_dmm_session_owner(self):
        registry = getattr(self, "instrument_registry", None)
        if registry is None:
            return
        from core import dmm_reader
        dmm_reader.bind_instrument_registry(registry)

    def start_test(self):
        """
        Start test after validation.
        Shows calibration dialog ONLY when No Junction Box / normal mode.
        """
        latency_logger = getattr(self, "_log_start_latency", None)
        if callable(latency_logger):
            latency_logger("START_CLICKED", reset=True)
        # ── Guard: ignore duplicate clicks while a test is already running ──
        if (self.test_running
                or getattr(self, "_abort_terminal", False)
                or getattr(self, "_abort_request_in_progress", False)):
            _worker_diagnostic(
                self,
                "Start rejected by lifecycle guard: "
                f"test_running={self.test_running}, "
                f"abort_terminal={getattr(self, '_abort_terminal', False)}, "
                f"abort_in_progress={getattr(self, '_abort_request_in_progress', False)}",
            )
            return
        if callable(latency_logger):
            latency_logger("PREVIOUS_ABORT_STATE_CHECKED")

        # ── Guard 2: configuration must be locked before anything else ──
        if not self.config_locked:
            self.show_validation_error(
                "Please fill in all fields and click 'Lock On' before starting the test."
            )
            return
        # Validate control panel
        if not self.validate_control_panel():
            return
        _diagnostic_mode = "Junction Box" if self.is_junction_box_mode() else "Station Box"
        begin_test_run(self, f"Full Test / {_diagnostic_mode}", self.instrument_registry, self.psu_owner)
        if self.is_junction_box_mode():
            crash_event("JNBX_RESOURCES_BOUND", screen=self, mode=_diagnostic_mode,
                        registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))
        crash_event("FULL_TEST_STARTED", screen=self, mode=_diagnostic_mode,
                    registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None),
                    test_generation=getattr(self, "_test_generation", 0) + 1)
        crash_event("FULL_TEST_JNBX_STARTED" if self.is_junction_box_mode()
                    else "FULL_TEST_STBX_STARTED", screen=self, mode=_diagnostic_mode,
                    registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))
        self._test_generation = getattr(self, "_test_generation", 0) + 1
        self._release_completed_worker_refs()
        self._test_lifecycle_active = True
        app = QApplication.instance()
        register_test = getattr(app, "register_test_screen", None)
        if callable(register_test):
            register_test(self)
        self._abort_report_save_started = False
        self._abort_terminal = False
        self._abort_report_decision_pending = False
        self._abort_close_allowed = False
        self._abort_worker_completion_ids = set()
        self._abort_report_path = None
        self._abort_pdf_path = None
        self._reset_inspection_pause()
        self.log_signal.emit("Connecting with peripheral devices...", False)
        self._disconnect_done = False
        self._psu_error_handled = False
        self._disconnect_in_progress = False
        self._reconnect_in_progress = False
        self._disconnect_in_progress_psu = False
        self._psu_shutdown_in_progress = False
        self._reconnect_generation += 1
        self.voltage_stop_event.clear()
        self.overall_test_passed = True
        self.abort_event.clear()
        self._abort_source = None
        self._bind_dmm_session_owner()
        self.operator_event.clear()
        self._psu_ready_event.set()
        self._relay_ready_event.set()
        self._reconnect_event.clear()
        self.channel_ocp_limits.clear()
        self._ocp_tripped_channels.clear()
        RelayStateTracker.clear()

        # ── Register this screen for the relay wrappers, clear stale state ──
        self._relay_error_active = False
        self._skip_relay_reset_on_abort = False
        self._user_abort_cleanup_active = False
        self._user_abort_cleanup_done = False
        self._completion_cleanup_started = False
        self._completion_cleanup_callback_handled = False
        self._completion_cleanup_success = False
        self._abort_ui_logs_cleared = False
        STM32RelayController.register_screen(self)
        install_default_state_popup(self)      # live "Switching S27 OFF… 4 of 90" popup
        STM32RelayController.reset_relay_error_state()
        self._popup_busy = False
        with self._popup_queue_lock:
            self._popup_queue.clear()

        # ── Fully stop (not just pause) listeners before we close their handles —
        # pause() only sets a flag and doesn't wait for an in-flight query to
        # finish, so closing psu_inst right after pause() can race a query
        # still executing on the listener thread. That race is a native VISA
        # driver call from two threads at once, which can crash the whole
        # process rather than raise a catchable Python exception.
        self.start_btn.setEnabled(False)
        self.abort_btn.setEnabled(False)
        self.back_btn.setEnabled(False)
        self._log_start_latency("DEVICE_SESSION_VALIDATION_STARTED")
        self._startup_preparation_thread = StartupPreparationThread(self)
        track_worker(self._startup_preparation_thread, label="FullTestStartupPreparation",
                     screen=self, mode=_diagnostic_mode,
                     registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))
        startup_worker = self._startup_preparation_thread
        generation = self._test_generation
        startup_worker.prepared.connect(
            lambda ready, error, g=generation, w=startup_worker:
                self._on_startup_prepared_for_generation(g, w, ready, error)
        )
        self._startup_preparation_thread.start()
        return

    def _log_start_latency(self, event: str, reset: bool = False):
        """Emit monotonic startup checkpoints without adding GUI-thread waits."""
        now = time.perf_counter()
        if reset or not hasattr(self, "_start_latency_origin"):
            self._start_latency_origin = now
        elapsed_ms = (now - self._start_latency_origin) * 1000.0
        print(f"[START LATENCY] event={event} elapsed_ms={elapsed_ms:.1f}", flush=True)

    def _on_startup_prepared_for_generation(self, generation, worker, ready, error):
        if (generation != getattr(self, "_test_generation", None)
                or worker is not getattr(self, "_startup_preparation_thread", None)):
            _worker_diagnostic(self, f"Ignoring stale startup result for generation {generation}")
            return
        self._log_start_latency("DEVICE_SESSION_VALIDATION_COMPLETED")
        self._on_startup_prepared(ready, error)

    def _release_completed_worker_refs(self):
        """Drop only stopped worker objects; live owners remain referenced."""
        for name in (
            "_startup_preparation_thread", "init_thread", "psu_thread",
            "_abort_wait_thread", "_abort_worker", "_abort_report_thread",
            "_completion_cleanup_thread", "_disconnect_cleanup_thread",
        ):
            worker = getattr(self, name, None)
            if worker is None:
                continue
            is_running = getattr(worker, "isRunning", None)
            if not callable(is_running):
                continue
            try:
                stopped = not is_running()
            except RuntimeError:
                stopped = True
            if stopped:
                setattr(self, name, None)

    def _on_startup_prepared(self, ready: bool, error: str):
        if getattr(self, "_startup_close_pending", False):
            self._startup_close_pending = False
            QTimer.singleShot(0, self.close)
            return
        if self.abort_event.is_set():
            crash_event("FULL_TEST_STARTUP_CANCELLED", screen=self,
                        registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))
            end_test_run(self, "aborted during startup",
                         getattr(self, "instrument_registry", None), getattr(self, "psu_owner", None))
            self.test_running = False
            self._test_lifecycle_active = False
            self.start_btn.setEnabled(True)
            self.abort_btn.setEnabled(True)
            self.back_btn.setEnabled(True)
            return
        self.abort_btn.setEnabled(True)
        self.back_btn.setEnabled(True)
        if not ready:
            self._startup_failure_detail = error
            crash_event("FULL_TEST_STARTUP_FAILED", screen=self,
                        registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None),
                        error_type="startup_not_ready")
            end_test_run(self, "startup_failed",
                         getattr(self, "instrument_registry", None), getattr(self, "psu_owner", None))
            self.test_running = False
            self._test_lifecycle_active = False
            self.start_btn.setEnabled(True)
            self.back_btn.setEnabled(True)
            if error:
                print(f"[STARTUP] {error}")
            show_startup_failure_dialog(self)
            return

        # ── Rename log file to reflect mode, model, and time ──────────────
        _log_time = datetime.now().strftime("%d%m%Y_%H%M%S")
        if self.is_junction_box_mode():
            _jbox_model = (
                self.jbox_combo.currentText().strip()
                    .replace("N200 - ", "N200-")
                    .replace(" ", "-")
            )
            _log_name = f"FT_JNBX_{_jbox_model}_{_log_time}.log"
        else:
            _stbx_model = (
                self.alhx_combo.currentText().strip()
                    .replace("N200 - ", "N200-")
                    .replace(" ", "-")
            )
            _log_name = f"FT_STBX_{_stbx_model}_{_log_time}.log"

        self.logger = Logger(TEST_LOGS_DIR / _log_name)
        # ───────────────────────────────────────────────────────────────────

        self.lock_btn.setEnabled(False)
        self.start_btn.setEnabled(False)
        
        model = self.alhx_combo.currentText().strip()
        now = datetime.now()
        # ==========================================================
        # 🔴 CASE 1: JUNCTION BOX MODE (ALH4)
        # ==========================================================
        if self.is_junction_box_mode():
            set_generator_scale_factor(9.00)
            # 🔥 Load separate Junction Box template
            create_model_report("N200 - ALH4")   # Your separate JB template name

            # Employee Details
            write_excel("E3", self.session_name)
            write_excel("E4", self.session_id)

            # Station Box (ALH2 forced)
            write_excel("E5", model)
            write_excel("E6", self.alhx_serial.text().strip())
            write_excel("E8", self.mod_combo.text().strip())

            # 🔥 Junction Box Fields (Different Layout Area)
            write_excel("H3", "N200 - ALH4")
            write_excel("H4", self.jbox_serial.text().strip())
            write_excel("H5", self.mod_jbox_combo.text().strip())

            write_excel("E7", "Full Test Run - With Junction Box")

            write_excel("L4", now.strftime("%d-%m-%Y"))
            write_excel("L5", now.strftime("%H-%M-%S"))
        else:
            set_generator_scale_factor(1.66)
            create_model_report(model)
            # ================= HEADER DATA WRITE =================

            # Employee Details
            write_excel("C3", self.session_name)          # Employee Name
            write_excel("C4", self.session_id)            # Employee ID

            # LRU / Model
            write_excel("C5", model)                      # LRU (ALH1/2/3)

            # Serial Number
            write_excel("C6", self.alhx_serial.text().strip())

            # Test Type
            write_excel("C7", "Full test run")
            # MOD (ALH Module)
            write_excel("F3", self.mod_combo.text().strip())

            # Date & Time
            write_excel("J4", now.strftime("%d-%m-%Y"))   # Date
            write_excel("J5", now.strftime("%H-%M-%S"))   # Time
        # ✅ If Junction box mode (ALH4) → skip calibration popup
        if self.is_junction_box_mode():
            self.abort_event.clear()
            self.test_running = True
            self.logger.log("Junction Box mode ", False)
            self.log_text.clear()
            install_apx_recovery_hooks(self)   # ← ADD
            install_relay_hooks(self)
            # ✅ Run initialization in background thread
            self._launch_initialization_timed()
            return

        # ✅ Normal mode → show calibration popup
        calibration = CalibrationPopup(self, model=self.alhx_combo.currentText().strip())
        if calibration.exec_() == QDialog.Accepted:
            self.abort_event.clear()
            self.test_running = True
            self.logger.log("Calibration acknowledged - Starting test initialization", False)
            self.log_text.clear()
            install_apx_recovery_hooks(self) 
            install_relay_hooks(self)# ← ADD
            # ✅ Run initialization in background thread
            self._launch_initialization_timed()
        else:
            self.test_running = False
            self._test_lifecycle_active = False
            self.start_btn.setEnabled(True)
            self.abort_btn.setEnabled(True)
            self.back_btn.setEnabled(True)



    def _launch_initialization_timed(self):
        old = getattr(self, "init_thread", None)
        if old is not None and old.isRunning():
            _worker_diagnostic(self, "Duplicate initialization launch ignored; worker is already running")
            return
        started_at = datetime.now().astimezone().isoformat(timespec="milliseconds")
        tick = time.perf_counter()
        self.init_thread = InitializationThread(self)
        track_worker(self.init_thread, label="FullTestInitialization", screen=self,
                     registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))
        failed_signal = getattr(self.init_thread, "failed", None)
        if failed_signal is not None:
            failed_signal.connect(self._on_initialization_failed)
        self.init_thread.start()
        latency_logger = getattr(self, "_log_start_latency", None)
        if callable(latency_logger):
            latency_logger("INITIALIZATION_WORKER_STARTED")
        print(
            f"[STARTUP TIMING] Initialization worker launch start={started_at} "
            f"end={datetime.now().astimezone().isoformat(timespec='milliseconds')} "
            f"elapsed_ms={(time.perf_counter()-tick)*1000:.1f} result=OK"
        )

    def _on_initialization_failed(self, detail):
        """Restore the screen after the background startup sequence fails."""
        if self.abort_event.is_set() or getattr(self, "_exit_pending", False):
            return
        crash_event("FULL_TEST_INITIALIZATION_FAILED", screen=self,
                    registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None),
                    detail=str(detail)[:3000])
        end_test_run(self, "initialization_failed",
                     getattr(self, "instrument_registry", None), getattr(self, "psu_owner", None))
        _worker_diagnostic(self, f"Initialization failed: {detail}")
        self.test_running = False
        self._test_lifecycle_active = False
        self._abort_request_in_progress = False
        for name in ("start_btn", "abort_btn", "back_btn", "lock_btn"):
            button = getattr(self, name, None)
            if button is not None:
                button.setEnabled(True)
        remove_apx_recovery_hooks()
        remove_relay_hooks()
        remove_tuning_hooks()
        self.log_signal.emit("Hardware initialization failed. See terminal diagnostics.", True)
        self._queue_popup(
            "Initialization Failed",
            "Hardware initialization failed. See terminal diagnostics.",
            None, "ok", None,
        )

    def run_initialization(self):
        try:
            self.inspection_checkpoint()
            latency_logger = getattr(self, "_log_start_latency", None)
            if callable(latency_logger):
                latency_logger("FIRST_TEST_OPERATION_STARTED")
            if not self.is_junction_box_mode():
                box_init.run_init_sb(self)
            self.inspection_checkpoint()

            # Abort may have landed right as init finished — don't launch the test thread
            self.check_abort()

            self.psu_thread = PSUAutomationThread(self)
            track_worker(self.psu_thread, label="FullTestPSUAutomation", screen=self,
                         registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))
            finished_callback = getattr(self, "_inspection_worker_finished", None)
            if callable(finished_callback):
                generation = getattr(self, "_test_generation", None)
                self.psu_thread.finished.connect(
                    lambda g=generation: self._inspection_worker_finished_for_generation(g)
                )
            self.psu_thread.start()
            if callable(latency_logger):
                latency_logger("TEST_WORKER_STARTED")

        except Exception as e:
            err_str = str(e)
            if "TEST_ABORTED_BY_USER" in err_str:
                print("[INIT] Initialization aborted by user.")
                return
            raise

    def _inspection_worker_finished_for_generation(self, generation):
        if generation != getattr(self, "_test_generation", None):
            _worker_diagnostic(self, f"Ignoring stale test-worker completion for generation {generation}")
            return
        self._inspection_worker_finished()

    def _inspection_worker_finished(self):
        InspectionPauseMixin._inspection_worker_finished(self)


        

    def _adopt_psu_session(self, handle):
        """Publish a reconnect replacement to the shared connection owner."""
        with self.psu_lock:
            self.psu_inst = handle
            if self.psu_owner is not None:
                publish = getattr(self.psu_owner, "publish_psu_session", None)
                if callable(publish):
                    publish(handle, "Full Test reconnect")
                else:
                    self.psu_owner.psu_inst = handle

    def _parse_log_line(self, message: str):
        return parse_log_line(
            message, pass_color="#4caf50", fail_color="#ef5350",
            default_color="#cccccc",
        )

    def append_log(self, message: str, error: bool = False):
        message = str(message)
        self.logger.log(message, error)
        if getattr(self, "_psu_error_handled", False):
            reconnect_keywords = ("PSU", "🔁", "✅", "⚠", "❌", "Relay", "reconnect", "Restoring")
            if not any(keyword in message for keyword in reconnect_keywords):
                return
        if getattr(self, "_abort_ui_logs_cleared", False):
            return
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.logs_history.append((timestamp, message, error))

        scrollbar_getter = getattr(self.log_text, "verticalScrollBar", None)
        scrollbar = scrollbar_getter() if callable(scrollbar_getter) else None
        previous_scroll = scrollbar.value() if scrollbar is not None else 0
        follow_bottom = scrollbar is None or previous_scroll >= scrollbar.maximum() - 2
        cursor = self.log_text.textCursor()
        cursor.movePosition(cursor.End)

        def insert(text, color):
            fmt = self.log_text.currentCharFormat()
            fmt.setForeground(QColor(color))
            cursor.insertText(text, fmt)

        insert(f"[{timestamp}] ", "#666666")
        if error:
            insert(message + "\n", "#ef5350")
        elif message.startswith("==========") and message.endswith("=========="):
            insert(message + "\n", "#fbc02d")
        else:
            try:
                parts = self._parse_log_line(message)
            except Exception as exc:
                print(f"[LOG RENDER] Full Test formatting failed: {type(exc).__name__}: {exc}")
                parts = [(message, "#cccccc")]
            for text, color in parts:
                insert(text, color)
            insert("\n", "#cccccc")

        self.log_text.setTextCursor(cursor)
        if scrollbar is not None:
            scrollbar.setValue(scrollbar.maximum() if follow_bottom else previous_scroll)

    def show_test_completion(self):
        if getattr(self, "_abort_request_in_progress", False) or getattr(self, "_exit_pending", False):
            return
        if getattr(self, "_completion_cleanup_started", False):
            return
        self._completion_cleanup_started = True
        self._completion_cleanup_callback_handled = False
        self._completion_cleanup_success = False
        self._psu_error_handled = True
        self._disconnect_in_progress = True
        self._psu_shutdown_in_progress = True
        self._completion_cleanup_thread = CompletionCleanupThread(self)
        track_worker(self._completion_cleanup_thread, label="FullTestCompletionCleanup",
                     screen=self, registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))
        self._completion_cleanup_thread.finished.connect(
            lambda s=self: (
                crash_event("FULL_TEST_STBX_WORKERS_FINISHED"
                            if not s.is_junction_box_mode() else "FULL_TEST_JNBX_WORKERS_FINISHED",
                            screen=s, mode="Junction Box" if s.is_junction_box_mode() else "Station Box",
                            registry=getattr(s, "instrument_registry", None),
                            owner=getattr(s, "psu_owner", None)),
                end_test_run(s, getattr(s, "test_result", None) or "completed",
                             getattr(s, "instrument_registry", None),
                             getattr(s, "psu_owner", None)),
            )
        )
        self._completion_cleanup_thread.cleanup_done.connect(self._on_completion_cleanup_done)
        self._completion_cleanup_thread.start()

    def _on_completion_cleanup_done(self, success, error):
        if getattr(self, "_completion_cleanup_callback_handled", False):
            return
        self._completion_cleanup_callback_handled = True
        self._completion_cleanup_success = bool(success)
        if not success:
            self.log_signal.emit(f"Completion hardware cleanup failed: {error}", True)
        self._finish_test_completion()

    def _finish_test_completion(self):
        self.test_running = False
        self._test_lifecycle_active = False

        cleanup_ok = getattr(self, "_completion_cleanup_success", True)
        self.hardware_safety_status = "PASS" if cleanup_ok else "FAIL"
        crash_event("FULL_TEST_CLEANUP_COMPLETED", screen=self,
                    mode="Junction Box" if self.is_junction_box_mode() else "Station Box",
                    registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None),
                    hardware_safety_status=self.hardware_safety_status)
        if not self.is_junction_box_mode():
            crash_event("FULL_TEST_STBX_CLEANUP_COMPLETED", screen=self, mode="Station Box",
                        registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None),
                        hardware_safety_status=self.hardware_safety_status)
        self.start_btn.setEnabled(cleanup_ok)
        self.back_btn.setEnabled(cleanup_ok)
        
        self.lock_btn.setEnabled(True)       # ← re-enable lock button
        result_cell = "L6" if self.is_junction_box_mode() else "J6"
        # Save completed individual entries, then read the persisted outcomes.
        # Hardware safety and report I/O are tracked independently from this
        # measurement result.
        report_ready = bool(finalize_report())
        result_read_failed = False
        try:
            result = get_report_test_result() if report_ready else None
        except Exception as exc:
            print(f"[REPORT] Saved test-result read failed: {type(exc).__name__}: {exc}")
            result = None
            result_read_failed = True
        self.test_result = result
        self.report_finalization_status = "PENDING"
        if not cleanup_ok:
            report_ready = False
            self.report_finalization_status = "BLOCKED_HARDWARE_SAFETY"
        elif not report_ready or result_read_failed:
            report_ready = False
            self.report_finalization_status = "FAILED"
        elif result not in {"PASS", "FAIL"}:
            report_ready = False
            self.report_finalization_status = "NO_TEST_RESULT"
        else:
            report_ready = bool(write_excel(result_cell, result))
            self.report_finalization_status = "READY" if report_ready else "FAILED"
        try:
            remove_apx_recovery_hooks()
            remove_relay_hooks()
        except Exception:
            pass
        # ================= RENAME FILE WITH FINAL NAME =================

        model_short = self.alhx_combo.currentText().strip().replace("N200 - ", "N200-").replace(" ", "-")
        jbox_short = self.jbox_combo.currentText().strip().replace("N200 - ", "N200-").replace(" ", "-")
        date_str = dt.now().strftime("%d%m%Y")
        time_str = dt.now().strftime("%H%M")

        if self.is_junction_box_mode():
            serial = self.jbox_serial.text().strip().replace(" ", "_") or "UNKNOWN"
            final_name = f"FT_{jbox_short}_JNBX_{serial}_{result}_{date_str}_{time_str}"
        else:
            serial = self.alhx_serial.text().strip().replace(" ", "_") or "UNKNOWN"
            final_name = f"FT_{model_short}_STBX_{serial}_{result}_{date_str}_{time_str}"
        report_path = rename_report(final_name) if report_ready else None
        if report_ready and (not report_path or final_name not in Path(report_path).stem):
            report_ready = False
            if cleanup_ok:
                self.report_finalization_status = "FAILED"

        # ================= SHOW POPUP ONCE AFTER RESULT WRITTEN =================
        # Full test → save as xlsx
        if report_ready:
            completion = TestCompletionModal(self, report_path=report_path, save_as_pdf=True, result=result)
            dialog_result = completion.exec_()
        elif self.report_finalization_status == "NO_TEST_RESULT":
            QMessageBox.warning(
                self, "No Final Test Result",
                "No final measurement result was recorded. No PASS/FAIL report was published.",
            )
        else:
            QMessageBox.warning(
                self,
                "Hardware Cleanup Incomplete" if not cleanup_ok else "Report Finalization Failed",
                ("Required hardware cleanup was not verified. The completion report was not published."
                 if not cleanup_ok else
                 ("Saved result entries could not be read. No completion report was published."
                  if result_read_failed else
                  "The final report could not be saved. No completion report was published.")),
            )

        crash_event("FULL_TEST_COMPLETED", screen=self,
                    mode="Junction Box" if self.is_junction_box_mode() else "Station Box",
                    registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None),
                    test_result=self.test_result,
                    hardware_safety_status=self.hardware_safety_status,
                    report_finalization_status=self.report_finalization_status)

        self._per_test_results = {}
        self.overall_test_passed = True  # reset for next run
        self.channel_ocp_limits.clear()
        self._ocp_tripped_channels.clear()
        self._disconnect_done = False
        self._psu_error_handled = False
        self._disconnect_in_progress = False
        self._reconnect_in_progress = False
        self._psu_shutdown_in_progress = False
        self.voltage_stop_event.clear()
        self.abort_event.clear()
        self.operator_event.clear()
        self._reconnect_event.clear()
        self._awaiting_reconnect_ack = False
        self._psu_ready_event.set()
        if getattr(self, "osc_conn", None):
            from devices.oscilloscope_connection import release_test_oscilloscope
            release_test_oscilloscope(self)
        # Unlock the control panel after test completion and cleanup.
        self.unlock_configuration()
        self.lock_btn.setEnabled(True)
        self.logs_history.clear()
        self.log_text.clear()
        if not cleanup_ok:
            self.back_btn.setEnabled(False)
            self.abort_btn.setEnabled(False)
        
    def disconnect_and_return(self):
        """
        DISCONNECT button handler.
        Turns off all PSU channels (with automatic rediscovery/retry if the
        current PSU handle is stale) and returns to the connection screen.
        No ISTJ CONTROLLER serial handshake — that's been removed from this path.
        """
        if (getattr(self, "_abort_request_in_progress", False)
                or getattr(self, "_abort_confirmation_open", False)):
            return
        if getattr(self, "test_running", False):
            QMessageBox.warning(
                self, "Test Running",
                "A test is currently running. Please complete the test or abort the test to return to the connection screen.",
                QMessageBox.Ok,
            )
            return
        app = QApplication.instance()
        request_shutdown = getattr(app, "_request_psu_disconnect", None)
        if callable(request_shutdown):
            worker = getattr(self, "_disconnect_cleanup_thread", None)
            if worker is not None and worker.isRunning():
                return
            self._disconnect_in_progress = True
            self._psu_shutdown_in_progress = True
            for name in ("start_btn", "abort_btn", "back_btn"):
                button = getattr(self, name, None)
                if button is not None:
                    button.setEnabled(False)
            if request_shutdown(self, self._on_explicit_disconnect_finished):
                return
            self._disconnect_in_progress = False
            self._psu_shutdown_in_progress = False
            for name in ("start_btn", "abort_btn", "back_btn"):
                button = getattr(self, name, None)
                if button is not None:
                    button.setEnabled(True)
            self.log_signal.emit("PSU shutdown is already in progress.", True)
            return
        self.log_signal.emit(
            "Application PSU shutdown coordinator unavailable; PSU state was not changed.", True
        )
        QMessageBox.critical(
            self, "Disconnect Unavailable",
            "The application PSU shutdown coordinator is unavailable. "
            "No PSU shutdown was attempted.",
        )

    def _on_explicit_disconnect_finished(self, success, error, already_disconnected=False):
        dialog = DisconnectResultDialog(success, self)
        if not success:
            QMessageBox.critical(self, "Disconnect Failed", error or "PSU shutdown could not be verified.")
            self._disconnect_in_progress = False
            self._psu_shutdown_in_progress = False
            for name in ("start_btn", "abort_btn", "back_btn"):
                button = getattr(self, name, None)
                if button is not None:
                    button.setEnabled(True)
            return
        dialog.exec_()
        self._psu_already_confirmed_off = True
        self._safe_to_close = True
        self.return_to_connection.emit()
        self.close()


    def _hide_popups_for_abort(self):
        """Hide every visible non-modal popup (operator popups) and return them."""
        hidden = []
        for w in QApplication.topLevelWidgets():
            if w is self:
                continue
            try:
                if (isinstance(w, QDialog) and w.isVisible()
                        and w.windowModality() == Qt.NonModal):
                    w.hide()
                    hidden.append(w)
            except RuntimeError:
                pass   # widget already destroyed
        return hidden

    def _restore_hidden_popups(self, hidden):
        for w in hidden:
            try:
                w.show()
                w.raise_()
            except RuntimeError:
                pass

    def abort_test(self):
        if (getattr(self, "_abort_request_in_progress", False)
                or getattr(self, "_abort_confirmation_open", False)):
            return
        disconnect = getattr(self, "_disconnect_cleanup_thread", None)
        if disconnect is not None and disconnect.isRunning():
            return
        if not self.test_running:
            popup = OperatorInfoPopup(
                title="Abort Test",
                message="No test is currently running.",
                image_path=RESOURCES_DIR / "remove.png",
                buttons="ok",
                timer_seconds=None,
                image_size=96,
                parent=self,
            )
            popup.exec_()
            return
        completion = getattr(self, "_completion_cleanup_thread", None)
        if completion is not None and completion.isRunning():
            self.log_signal.emit("Normal completion cleanup is already running; abort will not start a competing cleanup.", True)
            return

        back_navigation_after_abort = getattr(
            self, "_back_abort_confirmation_accepted", False,
        )
        if back_navigation_after_abort:
            self._back_navigation_after_abort = True

        # Abort Test is an immediate command. Signal workers before dismissing
        # operator dialogs so a Retry/Continue callback cannot resume hardware
        # work while the GUI closes the popup.
        worker = getattr(self, "psu_thread", None) or getattr(self, "init_thread", None)
        operation = getattr(self, "_active_operation", None) or "test worker operation"
        print(
            f"[ABORT] event=ACTIVE_OPERATION_DETECTED worker={type(worker).__name__ if worker else 'none'} "
            f"operation={operation!r} generation={getattr(self, '_test_generation', 0)}",
            flush=True,
        )
        print(f"[ABORT] event=CANCELLATION_REQUESTED generation={getattr(self, '_test_generation', 0)}", flush=True)
        self._abort_source = "operator abort action"
        print(f"[FULL TEST] Abort event set by: {self._abort_source}")
        self.abort_event.set()
        self._abort_terminal = True
        self._abort_close_allowed = False
        self.test_running = False
        self._test_lifecycle_active = False
        relay_ready = getattr(self, "_relay_ready_event", None)
        if relay_ready is not None:
            relay_ready.set()
        self._relay_recovery_resume_pending = False
        self._relay_recovery_snapshot_required = False
        ready_event = getattr(self, "_psu_ready_event", None)
        if ready_event is not None:
            ready_event.set()  # wake relay/PSU recovery waiters immediately
        reconnect_event = getattr(self, "_reconnect_event", None)
        if reconnect_event is not None:
            reconnect_event.set()
        self._abort_request_in_progress = True
        self._abort_confirmation_open = False
        self._abort_pending_event.set()
        cancel_inspection = getattr(self, "_cancel_inspection_pause", None)
        if cancel_inspection:
            cancel_inspection()
        self._psu_shutdown_in_progress = True   # bail any in-flight reconnect ASAP
        self._reconnect_generation += 1         # orphan any reconnect thread now running
        self.operator_event.set()          # unblock any operator_event.wait()
        self._popup_busy = False
        self.start_btn.setEnabled(False)
        self.abort_btn.setEnabled(False)
        self.abort_btn.setText("Abort Requested…")
        self.back_btn.setEnabled(False)
        self.log_signal.emit("Abort requested — waiting for the active operation to finish safely…", False)

        # Drop any test-flow popup still waiting in the queue — once abort
        # begins none of them should appear. Left unclear, closing the
        # currently-shown dialog below can trigger the next queued one to
        # pop up mid-abort, and if its widget gets force-closed in the same
        # tick that raises RuntimeError on the deleted Qt object.
        with self._popup_queue_lock:
            self._popup_queue.clear()

        self._force_close_all_dialogs()    # close open operator popups

        # Subscribe to the actual worker completion signals. The coordinator
        # waits off-GUI; this queued callback records when pending abort cleanup
        # can safely proceed and the coordinator then emits its single result.
        self._launch_abort_wait_coordinator()

    def _connect_abort_worker_completion_signals(self):
        connected = getattr(self, "_abort_worker_completion_ids", None)
        if connected is None:
            connected = self._abort_worker_completion_ids = set()
        workers = (
            getattr(self, "init_thread", None),
            getattr(self, "psu_thread", None),
            getattr(self, "_disconnect_cleanup_thread", None),
            getattr(self, "_completion_cleanup_thread", None),
        )
        for worker in workers:
            if worker is None or id(worker) in connected:
                continue
            worker.finished.connect(self._on_abort_active_worker_finished)
            connected.add(id(worker))

    def _launch_abort_wait_coordinator(self):
        current = getattr(self, "_abort_wait_thread", None)
        if current is not None and current.isRunning():
            return
        self._connect_abort_worker_completion_signals()
        self._abort_wait_thread = AbortWaitThread(self)
        track_worker(self._abort_wait_thread, label="FullTestAbortWait", screen=self,
                     registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))
        self._abort_wait_thread.workers_stopped.connect(self._on_abort_workers_stopped)
        self._abort_wait_thread.start()

    def _abort_coordination_workers_stopped(self):
        for worker in (
            getattr(self, "init_thread", None),
            getattr(self, "psu_thread", None),
            getattr(self, "_disconnect_cleanup_thread", None),
            getattr(self, "_completion_cleanup_thread", None),
        ):
            if worker is not None and worker is not QThread.currentThread() and worker.isRunning():
                return False
        return True

    def _on_abort_active_worker_finished(self):
        if not (getattr(self, "_abort_request_in_progress", False)
                or getattr(self, "_exit_waiting_for_abort", False)
                or getattr(self, "_exit_waiting_for_completion", False)):
            return
        self._connect_abort_worker_completion_signals()
        _worker_diagnostic(
            self,
            "Worker finished; checking the pending abort coordinator before hardware cleanup.",
        )
        if (getattr(self, "_abort_wait_timed_out", False)
                and self._abort_coordination_workers_stopped()):
            self._launch_abort_wait_coordinator()

    def _on_abort_workers_stopped(self, success=True, error=""):
        timeout_is_waiting_for_worker = (
            not success and "30000 ms waiting for" in str(error)
        )
        if timeout_is_waiting_for_worker:
            worker = getattr(self, "psu_thread", None) or getattr(self, "init_thread", None)
            _worker_diagnostic(
                self,
                f"[ABORT] event=CLEANUP_BLOCKED reason={error!r} "
                f"worker={type(worker).__name__ if worker else 'none'} "
                f"operation={getattr(self, '_active_operation', None) or 'unknown'} "
                f"generation={getattr(self, '_test_generation', 0)}",
            )
            from devices.apx_analyzer import apx_active_call_snapshot
            active_apx_call = apx_active_call_snapshot(self)
            if (active_apx_call is not None
                    and active_apx_call.get("test_generation") == getattr(self, "_test_generation", 0)):
                _worker_diagnostic(
                    self,
                    "[ABORT] event=APX_CLEANUP_WAITING_FOR_OWNERSHIP "
                    f"api_operation={active_apx_call['operation']!r} "
                    f"worker={active_apx_call['worker']!r} "
                    f"elapsed_ms={active_apx_call['elapsed_ms']:.1f} "
                    f"session_generation={active_apx_call['session_generation']} "
                    f"test_generation={active_apx_call['test_generation']}",
                )
            self._abort_wait_timed_out = True
            for name in ("start_btn", "abort_btn", "back_btn"):
                button = getattr(self, name, None)
                if button is not None:
                    button.setEnabled(False)
            self.log_signal.emit(
                "A hardware worker is still stopping; abort cleanup remains pending. "
                "No PSU, APx, or relay cleanup has started.", False,
            )
            if self._abort_coordination_workers_stopped():
                QTimer.singleShot(0, self._launch_abort_wait_coordinator)
            return

        if success and getattr(self, "_exit_waiting_for_completion", False):
            completion = getattr(self, "_completion_cleanup_thread", None)
            if completion is not None and not getattr(self, "_completion_cleanup_callback_handled", False):
                result = getattr(completion, "result", None) or (False, "Completion cleanup result unavailable")
                self._on_completion_cleanup_done(*result)
            self._exit_waiting_for_completion = False
            if self._exit_action == "back":
                if not getattr(self, "_completion_cleanup_success", False):
                    self._on_exit_finalized("back", False, "Completion cleanup was not verified; safe navigation remains blocked.")
                else:
                    self._on_exit_finalized("back", True, "")
            else:
                self._start_exit_finalization()
            return
        if getattr(self, "_abort_request_in_progress", False):
            if not success:
                self._abort_wait_timed_out = True
                for name in ("start_btn", "abort_btn", "back_btn"):
                    getattr(self, name).setEnabled(False)
                self.log_signal.emit(
                    f"Abort coordinator could not finish safely: {error}. "
                    "No further hardware cleanup was started.", True,
                )
                return
            self._abort_wait_timed_out = False
            generation = getattr(self, "_test_generation", 0)
            _worker_diagnostic(self, f"[ABORT] event=WORKER_FINISHED generation={generation}")
            _worker_diagnostic(self, f"[ABORT] event=HARDWARE_OWNERSHIP_RELEASED device=PSU generation={generation}")
            _worker_diagnostic(self, f"[ABORT] event=HARDWARE_OWNERSHIP_RELEASED device=APx generation={generation}")
            _worker_diagnostic(self, f"[ABORT] event=HARDWARE_OWNERSHIP_RELEASED device=Relay generation={generation}")
            if (getattr(self, "_exit_pending", False)
                    and not getattr(self, "_exit_waiting_for_abort", False)):
                if self._exit_action == "back":
                    self._on_exit_finalized("back", True, "")
                else:
                    self._start_pending_exit_cleanup()
            else:
                self._show_abort_save_dialog()

    def _show_abort_save_dialog(self):
        # --- build dialog ---
        class _AbortReportDecisionDialog(QDialog):
            """Require an explicit Save or Discard choice; X/Escape is not a choice."""
            def reject(dialog_self):
                return

            def closeEvent(dialog_self, event):
                event.ignore()

        dlg = _AbortReportDecisionDialog(self)
        dlg.setWindowTitle("Test Aborted")
        dlg.setModal(True)
        dlg.setFixedWidth(420)

        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(16)

        icon_label = QLabel()
        icon_label.setPixmap(load_ui_icon("warning.svg").pixmap(36, 36))
        icon_label.setFont(QFont("Arial", 28))
        icon_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(icon_label)

        title_label = QLabel("Test was aborted")
        title_label.setFont(QFont("Arial", 13, QFont.Bold))
        title_label.setAlignment(Qt.AlignCenter)
        title_label.setStyleSheet("color: #d32f2f;")
        layout.addWidget(title_label)

        body_label = QLabel(
            "Results collected so far have been recorded in the report.\n"
            "Would you like to save the partial report or discard it?"
        )
        body_label.setWordWrap(True)
        body_label.setAlignment(Qt.AlignCenter)
        body_label.setStyleSheet("color: #555555; font-size: 11px;")
        layout.addWidget(body_label)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(12)

        save_btn = QPushButton("Save Partial Report")
        set_labeled_button_icon(save_btn, "save.svg", "Save Partial Report")
        save_btn.setMinimumHeight(38)
        save_btn.setFont(QFont("Arial", 10, QFont.Bold))
        save_btn.setStyleSheet("""
            QPushButton {
                background-color: #1976d2;
                color: white;
                border: none;
                border-radius: 4px;
                padding: 8px 16px;
            }
            QPushButton:hover { background-color: #1565c0; }
            QPushButton:pressed { background-color: #0d47a1; }
        """)

        discard_btn = QPushButton("Discard")
        set_labeled_button_icon(discard_btn, "discard.svg", "Discard")
        discard_btn.setMinimumHeight(38)
        discard_btn.setFont(QFont("Arial", 10, QFont.Bold))
        discard_btn.setStyleSheet("""
            QPushButton {
                background-color: #757575;
                color: white;
                border: none;
                border-radius: 4px;
                padding: 8px 16px;
            }
            QPushButton:hover { background-color: #616161; }
            QPushButton:pressed { background-color: #424242; }
        """)

        btn_row.addWidget(save_btn)
        btn_row.addWidget(discard_btn)
        layout.addLayout(btn_row)

        self._abort_save_choice = None
        self._abort_report_decision_pending = True

        def on_save():
            self._abort_save_choice = "save"
            dlg.accept()

        def on_discard():
            self._abort_save_choice = "discard"
            dlg.accept()

        save_btn.clicked.connect(on_save)
        discard_btn.clicked.connect(on_discard)

        dlg.exec_()   # blocks until user clicks — main thread, no background threads running yet

        if self._abort_save_choice not in ("save", "discard"):
            self._abort_report_decision_pending = True
            QTimer.singleShot(0, self._show_abort_save_dialog)
            return
        self._abort_report_decision_pending = False

        # ── Save report and show TestCompletionModal FIRST ──────────
        if self._abort_save_choice == "save":
            model_short = self.alhx_combo.currentText().strip().replace("N200 - ", "N200-").replace(" ", "-")
            is_jbox = self.is_junction_box_mode()
            source_serial = self.jbox_serial if is_jbox else self.alhx_serial
            serial = source_serial.text().strip().replace(" ", "_") or "UNKNOWN"
            self._abort_report_request = (model_short, is_jbox, serial)
        else:
            self._abort_report_request = None
        self._abort_discard_pending = self._abort_save_choice != "save"
        self._abort_report_finished = False
        self._abort_report_started_after_cleanup = False

        self._start_abort_cleanup()

    def _on_abort_report_done(self, pdf_path, error):
        if error:
            self.log_signal.emit(f"Report save failed: {error}", True)
            QMessageBox.critical(
                self, "Partial Report Save Failed",
                f"The partial Excel report may have been retained, but its PDF was not verified.\n\n{error}",
            )
        else:
            QMessageBox.information(
                self, "Partial Report Saved",
                f"The partial PDF report was created and verified:\n{pdf_path}",
            )
        self._abort_report_finished = True
        self._on_abort_finished()

    def _start_abort_cleanup(self):
        _worker_diagnostic(
            self, f"[ABORT] event=CLEANUP_STARTED generation={getattr(self, '_test_generation', 0)}",
        )
        self.log_signal.emit("Stopping test… switching all relays to default state.", False)
        old = getattr(self, "_abort_worker", None)
        if old is not None and old.isRunning():
            self.log_signal.emit("Abort cleanup is already running.", True)
            return
        self._abort_relay_reset_result = "not_attempted"
        allow_relay_reset = not getattr(self, "_skip_relay_reset_on_abort", False)
        self._abort_worker = AbortWorkerThread(
            self, reset_relays=allow_relay_reset, user_abort_sequence=True,
        )
        track_worker(self._abort_worker, label="FullTestAbortCleanup", screen=self,
                     registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))
        self._abort_worker.finished.connect(self._on_abort_finished)
        self._abort_worker.start()


    def _save_aborted_report(self, model_short, is_jbox, serial):
        """Finalize recorded measurements once with an ABORTED run status."""
        if getattr(self, "_abort_report_save_started", False):
            raise RuntimeError("Partial report export has already been attempted for this abort")
        self._abort_report_save_started = True
        date_str = dt.now().strftime("%d%m%Y")
        time_str = dt.now().strftime("%H%M")
        if is_jbox:
            status_cell = "L6"
            final_name = f"ABORT_{model_short}_JNBX_{serial}_FAIL_ABORTED_{date_str}_{time_str}"
        else:
            status_cell = "J6"
            final_name = f"ABORT_{model_short}_STBX_{serial}_FAIL_ABORTED_{date_str}_{time_str}"

        if write_excel(status_cell, "ABORTED") is False:
            raise RuntimeError("Could not write ABORTED status to the partial report")
        if finalize_report() is False:
            raise RuntimeError("Could not finalize the partial report")
        candidate_name = final_name
        suffix = 1
        while (
            (TEST_REPORT_OUTPUT_DIR / f"{candidate_name}.xlsx").exists()
            or (PDF_TEST_REPORTS_DIR / f"{candidate_name}.pdf").exists()
        ):
            candidate_name = f"{final_name}_{suffix}"
            suffix += 1

        report_path = rename_report(candidate_name)
        if not report_path or candidate_name not in str(report_path):
            raise RuntimeError("Could not assign the partial report its final filename")
        report_file = Path(report_path).expanduser().resolve()
        if not report_file.is_file() or report_file.stat().st_size == 0:
            raise FileNotFoundError(f"Finalized partial Excel report is missing or empty: {report_file}")

        pdf_path = export_test_report_pdf(report_file)
        self._abort_report_result = "ABORTED"
        self._abort_report_path = str(report_file)
        self._abort_pdf_path = str(pdf_path)
        self.log_signal.emit(f"Partial PDF report saved: {pdf_path}", False)
        return str(pdf_path)

    def _on_abort_finished(self):
        """
        Called on main thread when AbortWorkerThread finishes.
        Relays are now in default state — safe to clear logs and reset state.
        TestCompletionModal was already shown BEFORE this point.
        No popup is shown for this step anymore.
        """
        if getattr(self, "_abort_report_request", None) and not getattr(self, "_abort_report_finished", False):
            if not getattr(self, "_abort_report_started_after_cleanup", False):
                self._abort_report_started_after_cleanup = True
                model_short, is_jbox, serial = self._abort_report_request
                self._abort_report_thread = AbortReportThread(self, model_short, is_jbox, serial)
                track_worker(self._abort_report_thread, label="FullTestAbortReport", screen=self,
                             registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))
                self._abort_report_thread.report_done.connect(self._on_abort_report_done)
                self._abort_report_thread.start()
            return
        if getattr(self, "_abort_discard_pending", False) and not getattr(self, "_abort_report_finished", False):
            if discard_active_report():
                self.log_signal.emit("Partial report discarded.", False)
            else:
                self.log_signal.emit("No uncommitted partial report was available to discard.", True)
            self._abort_report_finished = True
        # ── Clear popup queue so stale PSU popups don't resurface after abort ──
        with self._popup_queue_lock:
            self._popup_queue.clear()
        self._popup_busy = False
        for channel in (1, 2):
            channel_ok = getattr(self, "_abort_psu_off_results", {}).get(channel, False)
            _worker_diagnostic(self, f"PSU CH{channel} OFF {'command sent' if channel_ok else 'command failed'} (final abort state)")
            if not channel_ok:
                self.log_signal.emit(f"PSU CH{channel} OFF command failed.", True)
        apx_ok = getattr(self, "_abort_apx_shutdown_ok", False)
        _worker_diagnostic(self, "APx generator OFF confirmed; APx session retained" if apx_ok else "APx generator OFF failed; APx session retained")
        if not apx_ok:
            self.log_signal.emit("APx generator OFF could not be verified.", True)
        result_messages = {
            "success": ("Relay reset successful", False),
            "failed": ("Relay reset failed", True),
            "skipped_unsafe_psu": ("Relay reset skipped — a PSU CH1/CH2 OFF command failed", True),
            "skipped_apx": ("Relay reset skipped — APx generator shutdown failed", True),
            "skipped_apx_generator_failed": ("Relay reset skipped — APx generator OFF was not confirmed", True),
            "skipped_unreliable_bus": ("Relay reset skipped — relay communication unavailable", True),
            "not_attempted": ("Relay reset not attempted", True),
        }
        message, is_error = result_messages.get(
            getattr(self, "_abort_relay_reset_result", "not_attempted"),
            ("Relay reset not attempted", True),
        )
        if is_error:
            self.log_signal.emit(message, True)
        else:
            _worker_diagnostic(self, message)
        cleanup_ok = (
            all(getattr(self, "_abort_psu_off_results", {}).get(ch, False) for ch in (1, 2))
            and getattr(self, "_abort_apx_shutdown_ok", False)
            and getattr(self, "_abort_relay_reset_result", "") == "success"
            and not getattr(getattr(self, "_abort_worker", None), "error", None)
        )
        _worker_diagnostic(
            self, f"[ABORT] event=CLEANUP_COMPLETED status={'SUCCESS' if cleanup_ok else 'INCOMPLETE'} "
            f"generation={getattr(self, '_test_generation', 0)}",
        )
        if getattr(self, "_exit_pending", False):
            self._back_navigation_after_abort = False
            error = getattr(getattr(self, "_abort_worker", None), "error", None)
            if (error or (getattr(self, "_exit_cleanup_started", False)
                          and not getattr(self, "_abort_shutdown_all_ok", False))):
                self._on_exit_finalized(
                    self._exit_action, False, error or "PSU shutdown did not verify."
                )
            else:
                self._start_exit_finalization()
            return
        self._abort_request_in_progress = False
        if not cleanup_ok:
            self._back_navigation_after_abort = False
            for name in ("start_btn", "back_btn", "abort_btn"):
                button = getattr(self, name, None)
                if button is not None:
                    button.setEnabled(False)
            self.log_signal.emit(
                "Cleanup is incomplete. Start remains disabled until PSU CH1/CH2 OFF commands succeed, "
                "APx generator OFF is sent, and relay reset is acknowledged. Hardware actions remain disabled.", True,
            )
            return
        # Keep the terminal guard through cleanup; clear it only after the
        # hardware cleanup and report decision have completed successfully.
        self._abort_terminal = False
        latency_logger = getattr(self, "_log_start_latency", None)
        if callable(latency_logger):
            latency_logger("CLEANUP_OWNERSHIP_RELEASED")
        if getattr(self, "_back_navigation_after_abort", False):
            self._back_navigation_after_abort = False
            self._exit_action = "back"
            self._exit_navigation_emitted = False
            self._on_exit_finalized("back", True, "")
            return
        if hasattr(self, "back_btn"):
            self.back_btn.setEnabled(True)
        if hasattr(self, "abort_btn"):
            self.abort_btn.setEnabled(True)
            self.abort_btn.setText("Abort Test")
        if hasattr(self, "start_btn"):
            self.start_btn.setEnabled(True)
        _worker_diagnostic(self, "Abort UI and device state finalization completed")
        self._test_lifecycle_active = False
        self._abort_close_allowed = True
        # Cleanup/report diagnostics have been emitted and persisted. Suppress
        # late queued UI logs, then clear the screen history as the final step.
        self._abort_ui_logs_cleared = True
        self.logs_history.clear()
        self.log_text.clear()


    def abort_test_internal(self, reset_relays=True, user_abort_sequence=False,
                            preserve_report=False):
        """Forcefully abort running test + cleanup"""

        if user_abort_sequence and getattr(self, "_user_abort_cleanup_done", False):
            return
        if getattr(self, "_user_abort_cleanup_active", False) and not user_abort_sequence:
            return
        if user_abort_sequence:
            self._user_abort_cleanup_active = True

        # ⚠️ DO NOT call _force_close_all_dialogs here — this runs on a background
        # thread during abort. Dialog closing must happen on the main thread only.
        # _force_close_all_dialogs() is called in abort_test() on the main thread.

        self._psu_shutdown_in_progress = True
        self._reconnect_generation += 1
        if not self.abort_event.is_set():
            self._abort_source = getattr(self, "_abort_source", None) or "internal abort cleanup"
            print(f"[FULL TEST] Abort event set by: {self._abort_source}")
        self.abort_event.set()          # make sure the test thread actually unwinds
        self._relay_recovery_resume_pending = False
        self._relay_recovery_snapshot_required = False
        self._psu_ready_event.set()     # unblock workers before cleanup joins them
        cancel_inspection = getattr(self, "_cancel_inspection_pause", None)
        if cancel_inspection:
            cancel_inspection()

        # Wait for the test/init threads to leave their instrument calls
        # before final PSU/APx cleanup begins.
        wait_for_worker(self.psu_thread, "PSU automation worker before abort cleanup")
        wait_for_worker(self.init_thread, "initialization worker before abort cleanup")

        if user_abort_sequence:
            _worker_diagnostic(self, "Confirmed-abort PSU shutdown stage started")
            psu_safe = self._abort_shutdown_psu_ch1_ch2(
                "confirmed abort", command_off=True, verify_output=False,
            )
            _worker_diagnostic(self, f"Confirmed-abort PSU shutdown {'completed' if psu_safe else 'failed'} "
                               f"(OFF command writes successful={psu_safe})")
            apx_safe = _turn_off_apx_generator_for_cleanup(self, "confirmed abort")
            self._abort_apx_shutdown_ok = apx_safe
            if not psu_safe:
                self._abort_relay_reset_result = "skipped_unsafe_psu"
                _worker_diagnostic(self,
                    "[RELAY RESET] Skipped: one or more PSU CH1/CH2 OFF command writes failed."
                )
            elif not apx_safe:
                self._abort_relay_reset_result = "skipped_apx_generator_failed"
                _worker_diagnostic(self,
                    "[RELAY RESET] Skipped: APx generator OFF was not confirmed; "
                    "relay reset preconditions are not verified."
                )
            elif getattr(self, "_skip_relay_reset_on_abort", False):
                self._abort_relay_reset_result = "skipped_unreliable_bus"
                _worker_diagnostic(self, "[RELAY RESET] Skipped: relay communication unavailable.")
            elif reset_relays:
                _worker_diagnostic(
                    self,
                    f"[ABORT] event=NEXT_CLEANUP_STAGE_STARTED stage=relay_reset generation={getattr(self, '_test_generation', 0)}",
                )
                relay_ok = _reset_relays_with_diagnostics(self, "confirmed abort")
                self._abort_relay_reset_result = "success" if relay_ok else "failed"
            else:
                self._abort_relay_reset_result = "skipped_unreliable_bus"
        else:
            self._abort_shutdown_all_ok = self._safe_shutdown_test_channels(
                context="abort" if not preserve_report else "pending exit"
            )
            apx_safe = _turn_off_apx_generator_for_cleanup(self, "abort cleanup")
            if reset_relays and self._abort_shutdown_all_ok and apx_safe:
                relay_ok = _reset_relays_with_diagnostics(self, "abort cleanup")
                self._abort_relay_reset_result = "success" if relay_ok else "failed"
            elif reset_relays:
                self._abort_relay_reset_result = (
                    "skipped_unsafe_psu" if not self._abort_shutdown_all_ok
                    else "skipped_apx_generator_failed"
                )
                _worker_diagnostic(self,
                    "[RELAY RESET] Skipped: PSU CH1/CH2 OFF or APx generator OFF "
                    "was not verified; relay reset preconditions are not verified."
                )

        try:
            self.unfreeze_psu_front_panel()
        except Exception:
            pass
        
        try:
            self.psu_send_command("*CLS")
            time.sleep(0.1)
            self.psu_send_command("SYST:LOC")
            time.sleep(0.1)
        except Exception:
            pass

        if not user_abort_sequence and not preserve_report:
            if not discard_active_report():
                self.log_signal.emit(
                    "No uncommitted report was available to discard during abort cleanup.", True
                )
        try:
            remove_apx_recovery_hooks()
            remove_relay_hooks()
        except Exception:
            pass
        remove_tuning_hooks()
        RelayStateTracker.clear()
        self.channel_ocp_limits.clear()
        self._ocp_tripped_channels.clear()
        self.test_running = False

        try:
            self.operator_event.set()
        except Exception:
            pass
        self._psu_ready_event.set()
        try:
            self.stop_voltage_monitoring()
        except Exception:
            pass

        self.ui_reset_after_abort_signal.emit()   # widgets touched on the GUI thread only
        self._disconnect_done = False
        self._psu_error_handled = False
        self._disconnect_in_progress = False
        self._reconnect_in_progress = False
        self._reconnect_event.clear()       
        self._awaiting_reconnect_ack = False 
        if user_abort_sequence:
            self._user_abort_cleanup_done = True
        self._user_abort_cleanup_active = False

        self.log_signal.emit("✗ Test aborted by user", True)


    def _force_close_all_dialogs(self):
        """
        Force close ALL modal/non-modal dialogs when device disconnects.
        """
        for widget in QApplication.topLevelWidgets():
            if widget is self:
                continue

            # Close all dialogs
            if isinstance(widget, QDialog):
                widget.reject()

            # Close any message boxes
            if isinstance(widget, QMessageBox):
                widget.close()

    def _stop_worker_thread(self, thread, label: str, graceful_ms: int = 20000, force_ms: int = 0):
        if thread is None or not thread.isRunning():
            return
        if thread.wait(graceful_ms):
            print(f"[{label}] stopped.")
            return
        # NEVER terminate(): the thread may be inside an APx COM/.NET or VISA call,
        # and killing it there can crash the whole process.
        print(f"[{label}] still finishing an instrument call after {graceful_ms}ms — not terminating")
        self.log_signal.emit(f"{label} is still finishing its current instrument call.", True)
        if thread not in _ORPHAN_THREADS:
            _ORPHAN_THREADS.append(thread)
        self._reset_psu_lock_if_stuck()
        STM32RelayController.reset_bus_lock_if_stuck()

    def _reset_psu_lock_if_stuck(self):
        """
        A forcefully terminated worker thread may have been killed while
        holding self.psu_lock. Python's Lock can't be force-released from
        outside, so if it's still locked, swap in a fresh one rather than
        let every future PSU command hang forever.
        """
        if self.psu_owner is not None:
            return
        try:
            if self.psu_lock.locked():
                self.log_signal.emit(
                    "⚠ PSU lock appeared stuck after forced stop — resetting it.", True
                )
                self.psu_lock = Lock()
        except Exception:
            pass

    def perform_disconnect_handshake(self) -> bool:
        """
        Perform disconnect handshake with microcontroller via serial.
        Reuses exact same serial scanning, CRC-8, and frame validation logic
        from ConnectionWorker.discover_microcontroller.
        """
        try:
            import serial
            import serial.tools.list_ports

            def crc8(data):
                crc = 0x00
                poly = 0x07
                for byte in data:
                    crc ^= byte
                    for _ in range(8):
                        if crc & 0x80:
                            crc = ((crc << 1) ^ poly) & 0xFF
                        else:
                            crc = (crc << 1) & 0xFF
                return crc

            ports = list(serial.tools.list_ports.comports())
            stm32_ports = []

            for port in ports:
                if any(k in port.description for k in ["Bluetooth", "Wireless", "Intel", "Modem"]):
                    continue
                if (port.vid == 0x0483 or "STM32" in port.description or
                    "ST-Link" in port.description or "USB Serial" in port.description):
                    stm32_ports.append(port.device)

            for port in stm32_ports:
                try:
                    with STM32RelayController._bus_lock:
                        ser = serial.Serial(port, 115200, timeout=2)

                        start, slave, length = 0x02, 0x35, 0x02
                        command, state = 0xFF, 0xE0
                        end, eof = 0x03, 0x0D

                        crc_val = crc8([start, slave, length, command, state, end, eof])
                        frame = bytearray([start, slave, length, command, state, crc_val, end, eof])

                        ser.write(frame)
                        time.sleep(0.5)

                        response = ser.read(8)
                        ser.close()

                    if len(response) != 8:
                        continue

                    rs, rsl, rl, rc, rst, rcrc, re, reof = response
                    if (rs == 0x02 and rsl == 0x35 and rl == 0x02 and re == 0x03 and reof == 0x0D):
                        if crc8([rs, rsl, rl, rc, rst, re, reof]) == rcrc:
                            if rc == 0xFF and rst == 0xE1:
                                return True
                except Exception:
                    continue

            return False

        except Exception:
            return False

    def _has_active_background_workers(self):
        reconnect_lock = getattr(self, "_reconnect_lock", None)
        try:
            if reconnect_lock is not None and reconnect_lock.locked():
                return True
        except Exception:
            pass
        workers = [
            getattr(self, name, None) for name in (
                "init_thread", "psu_thread", "voltage_monitor_thread",
                "_abort_wait_thread", "_abort_report_thread", "_abort_worker",
                "_exit_finalize_thread",
            )
        ]
        for worker in workers:
            try:
                if worker is not None and worker.isRunning():
                    return True
            except RuntimeError:
                continue
        return False

    def _begin_pending_exit(self, action):
        if getattr(self, "_safe_to_close", False):
            return
        if getattr(self, "_exit_pending", False):
            if action == "close":
                self._exit_action = "close"
            return

        self._exit_pending = True
        self._exit_navigation_emitted = False
        self._exit_action = action
        completion = getattr(self, "_completion_cleanup_thread", None)
        self._exit_waiting_for_completion = bool(
            completion is not None and completion.isRunning()
            and not getattr(self, "_completion_cleanup_callback_handled", False)
        )
        self._exit_cleanup_started = False
        self._exit_finalizer_started = False
        self._exit_waiting_for_abort = bool(
            getattr(self, "_abort_request_in_progress", False)
        )
        if self._exit_waiting_for_abort:
            return

        self._abort_request_in_progress = True
        self.abort_event.set()
        self._abort_pending_event.set()
        self.operator_event.set()
        self._psu_ready_event.set()
        self._reconnect_event.set()
        cancel_inspection = getattr(self, "_cancel_inspection_pause", None)
        if cancel_inspection:
            cancel_inspection()
        self._psu_shutdown_in_progress = True
        self._reconnect_generation += 1
        self.start_btn.setEnabled(False)
        self.abort_btn.setEnabled(False)
        self.back_btn.setEnabled(False)
        self.log_signal.emit("Stopping test safely before leaving this screen…", False)
        with self._popup_queue_lock:
            self._popup_queue.clear()
        self._force_close_all_dialogs()

        self._abort_wait_thread = AbortWaitThread(self)
        track_worker(self._abort_wait_thread, label="FullTestPendingExitWait", screen=self,
                     registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))
        self._abort_wait_thread.workers_stopped.connect(self._on_abort_workers_stopped)
        self._abort_wait_thread.start()

    def _start_pending_exit_cleanup(self):
        if not getattr(self, "_exit_pending", False):
            return
        if getattr(self, "_exit_waiting_for_completion", False):
            return
        if getattr(self, "_completion_cleanup_callback_handled", False):
            if self._exit_action == "back":
                if not getattr(self, "_completion_cleanup_success", False):
                    self._on_exit_finalized("back", False, "Completion cleanup was not verified; safe navigation remains blocked.")
                else:
                    self._on_exit_finalized("back", True, "")
            else:
                self._start_exit_finalization()
            return
        if getattr(self, "_exit_action", None) == "back":
            # Back is navigation after workers have stopped; it does not own
            # PSU-output shutdown or a relay sweep.
            self._exit_waiting_for_abort = False
            self._exit_cleanup_started = False
            self._abort_request_in_progress = False
            self._on_exit_finalized("back", True, "")
            return
        old = getattr(self, "_abort_worker", None)
        try:
            if old is not None and old.isRunning():
                return
        except RuntimeError:
            pass
        self._exit_waiting_for_abort = False
        self._exit_cleanup_started = True
        self._abort_worker = AbortWorkerThread(
            self, reset_relays=False, user_abort_sequence=False,
            preserve_report=True,
        )
        track_worker(self._abort_worker, label="FullTestPendingExitCleanup", screen=self,
                     registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))
        self._abort_worker.finished.connect(self._on_abort_finished)
        self._abort_worker.start()

    def _start_exit_finalization(self):
        if getattr(self, "_exit_action", None) == "back":
            self._on_exit_finalized("back", True, "")
            return
        if (getattr(self, "_exit_waiting_for_abort", False)
                and getattr(self, "_abort_relay_reset_result", "") in {
                    "failed", "skipped_unsafe_psu", "skipped_apx",
                }):
            self._on_exit_finalized(
                self._exit_action, False, "The existing abort cleanup reported an unsafe hardware state."
            )
            return
        if getattr(self, "_exit_finalizer_started", False):
            return
        self._exit_finalizer_started = True
        self._exit_finalize_thread = ExitFinalizeThread(self, self._exit_action)
        track_worker(self._exit_finalize_thread, label="FullTestExitFinalize", screen=self,
                     registry=getattr(self, "instrument_registry", None), owner=getattr(self, "psu_owner", None))
        self._exit_finalize_thread.finished.connect(self._on_exit_finalize_thread_finished)
        self._exit_finalize_thread.start()

    def _on_exit_finalize_thread_finished(self):
        result = getattr(self._exit_finalize_thread, "result", None)
        if result:
            self._on_exit_finalized(*result)

    def _on_exit_finalized(self, action, success, error):
        if success and action == "back" and getattr(self, "_exit_navigation_emitted", False):
            return
        if not success:
            self._exit_pending = False
            self._exit_cleanup_started = False
            self._exit_finalizer_started = False
            self._exit_waiting_for_abort = False
            self._exit_waiting_for_completion = False
            self._close_cleanup_failed = True
            self._abort_request_in_progress = False
            self.start_btn.setEnabled(True)
            self.abort_btn.setEnabled(True)
            self.abort_btn.setText("Abort Test")
            self.back_btn.setEnabled(True)
            QMessageBox.critical(
                self, "Shutdown Not Verified",
                f"The screen remains open because safe shutdown could not be verified.\n\n{error}\n\n"
                "Resolve the hardware issue and retry closing or navigating away.",
            )
            return

        if action != self._exit_action:
            self._exit_finalizer_started = False
            self._start_exit_finalization()
            return
        self._exit_pending = False
        self._exit_cleanup_started = False
        self._exit_finalizer_started = False
        self._exit_waiting_for_abort = False
        self._exit_waiting_for_completion = False
        self._close_cleanup_failed = False
        self._abort_request_in_progress = False
        if action == "close":
            self._safe_to_close = True
            self.close()
        else:
            self._exit_navigation_emitted = True
            self.return_to_test_selection.emit()
            app = QApplication.instance()
            if getattr(app, "current_screen", None) is self:
                show_selection = getattr(app, "show_test_selection", None)
                if callable(show_selection):
                    show_selection(source_screen=self)

    def closeEvent(self, event):
        abort_event = getattr(self, "abort_event", None)
        if (getattr(self, "_abort_terminal", False)
                or getattr(self, "_abort_request_in_progress", False)
                or (abort_event is not None and abort_event.is_set())):
            event.accept()
            return
        if (not self.test_running
                and not getattr(self, "_test_lifecycle_active", False)
                and getattr(self, "_completion_cleanup_callback_handled", False)):
            event.accept()
            return
        if (getattr(self, "_abort_close_allowed", False)
                and getattr(self, "_user_abort_cleanup_done", False)
                and not getattr(self, "_user_abort_cleanup_active", False)):
            event.accept()
            return
        startup = getattr(self, "_startup_preparation_thread", None)
        if startup is not None and startup.isRunning():
            self._startup_close_pending = True
            self.abort_event.set()
            event.ignore()
            self.log_signal.emit("Cancelling startup preparation before closing this screen.", False)
            return
        if getattr(self, "_safe_to_close", False):
            event.accept()
            return
        event.ignore()
        self._begin_pending_exit("close")

