from PyQt5.QtCore import *
from devices.device_types import DeviceType
from devices.device_listeners import (
    PSUListener, STM32Listener,
    OscilloscopeListener, DMMListener, AudioAnalyzerListener
)
import threading
import time
import sys
import uuid
from functools import wraps
from core.stm32_commands import STM32RelayController
from devices.instrument_registry import InstrumentRegistry
from core.crash_diagnostics import event as crash_event, track_worker


def _skip_if_osc_recovery_active(function):
    """Keep Device Monitor from racing a test-screen scope recovery."""
    @wraps(function)
    def _wrapped(self, *args, **kwargs):
        from devices.oscilloscope_connection import OSC_RECOVERY_LOCK
        if not OSC_RECOVERY_LOCK.acquire(blocking=False):
            return False
        try:
            return function(self, *args, **kwargs)
        finally:
            OSC_RECOVERY_LOCK.release()
    return _wrapped


def _serialize_visa_recovery(function):
    """Serialize retries for one instrument without blocking other devices."""
    @wraps(function)
    def _wrapped(self, *args, **kwargs):
        device = {
            "_try_reconnect_psu": "psu",
            "_try_reconnect_dmm": "dmm",
            "_try_reconnect_oscilloscope": "oscilloscope",
        }.get(function.__name__)
        lock = getattr(self, "_device_recovery_locks", {}).get(device)
        if lock is None:
            return function(self, *args, **kwargs)
        with lock:
            return function(self, *args, **kwargs)
    return _wrapped


def _guard_oscilloscope_session(*, blocking):
    """Serialize monitor session work against a test's borrowed scope lease."""
    def decorate(function):
        @wraps(function)
        def _wrapped(*args, **kwargs):
            from devices.oscilloscope_connection import OSC_SESSION_LOCK
            if not OSC_SESSION_LOCK.acquire(blocking=blocking):
                print(
                    f"[DEVICE RECONNECT] device=Oscilloscope event=DEFERRED "
                    "reason=active test owns VISA session", flush=True,
                )
                return False
            try:
                return function(*args, **kwargs)
            finally:
                OSC_SESSION_LOCK.release()
        return _wrapped
    return decorate


class _ApxReconnectThread(QThread):
    """
    Runs APx close/settle/reconnect off the GUI thread. Demo mode is closed
    and allowed to settle for seven seconds before the existing
    connect_apx() lifecycle is called.
    Emits result(ok, reason) exactly once. Owns no UI objects.
    """
    result = pyqtSignal(bool, str)

    def run(self):
        import devices.apx_analyzer as _apx_mod
        if self.isInterruptionRequested():
            self.result.emit(False, "Equipment monitoring stopped")
            return
        try:
            ok, _apx, reason = _apx_mod.reconnect_apx_session(
                settle_seconds=7.0,
                should_abort=self.isInterruptionRequested,
                force_refresh=True,
            )
            self.result.emit(bool(ok), "" if ok else reason)
        except Exception as exc:
            self.result.emit(False, str(exc))


class _DeviceReconnectThread(QThread):
    """Run an existing per-device recovery strategy without blocking Qt."""
    result = pyqtSignal(str, int, bool)

    def __init__(self, monitor, ui_name, generation, force_power_on=False,
                 lifecycle_generation=None, registry_generation=None):
        super().__init__()
        self.monitor = monitor
        self.ui_name = ui_name
        self.generation = generation
        self.force_power_on = force_power_on
        self.job_id = uuid.uuid4().hex
        self.device_identity = ui_name
        self.operation = "reconnect"
        self.lifecycle_generation = (
            monitor._lifecycle_generation if lifecycle_generation is None
            else lifecycle_generation
        )
        key = monitor._registry_key_for_ui(ui_name)
        self.registry_generation = (
            monitor.registry.get(key).generation if registry_generation is None
            else registry_generation
        )
        self.device_generation = generation
        self.cancel_event = threading.Event()
        self.state = "created"
        self.error = None

    def run(self):
        monitor = self.monitor
        self.state = "running"
        print(
            f"[DEVICE MONITOR] device={self.ui_name} job={self.job_id} "
            f"event=WORKER_STARTED lifecycle_generation={self.lifecycle_generation} "
            f"device_generation={self.device_generation}", flush=True,
        )
        if self.ui_name == "Audio Analyzer":
            self.state = "recovering"
            print(
                f"[DEVICE MONITOR] device={self.ui_name} job={self.job_id} "
                "event=RECOVERING", flush=True,
            )
        if not monitor._reconnect_job_is_current(self):
            self.state = "cancelled"
            self.result.emit(self.ui_name, self.generation, False)
            return
        strategies = {
            "PSU (Power Supply)": monitor._try_reconnect_psu,
            "Oscilloscope": monitor._try_reconnect_oscilloscope,
            "DMM (Digital Multimeter)": monitor._try_reconnect_dmm,
            "Microcontroller": lambda: monitor._try_reconnect_stm32(
                force_power_on=self.force_power_on,
                expected_generation=self.generation,
            ),
            "Audio Analyzer": monitor._try_reconnect_apx,
        }
        monitor._recovery_context.job = self
        try:
            if self.cancel_event.is_set() or not monitor._reconnect_job_is_current(self):
                self.state = "cancelled"
                self.result.emit(self.ui_name, self.generation, False)
                return
            recovered = bool(strategies[self.ui_name]())
            if self.cancel_event.is_set() or not monitor._reconnect_job_is_current(self):
                recovered = False
                self.state = "cancelled"
            else:
                if self.ui_name == "Audio Analyzer":
                    self.state = "reconnected" if recovered else "recovery_failed"
                else:
                    self.state = "finished"
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            self.state = "failed"
            print(f"[DEVICE RECOVERY] {self.ui_name} attempt failed: {type(exc).__name__}: {exc}", flush=True)
            recovered = False
        finally:
            try:
                del monitor._recovery_context.job
            except AttributeError:
                pass
        if not self.cancel_event.is_set() and monitor._reconnect_job_is_current(self):
            self.result.emit(self.ui_name, self.generation, recovered)
        print(
            f"[DEVICE MONITOR] device={self.ui_name} job={self.job_id} "
            f"event=WORKER_RESULT state={self.state} error={self.error or ''}", flush=True,
        )


class _DeviceRemovalThread(QThread):
    """Quiesce a listener and retire a physically removed VISA handle off Qt."""

    def __init__(self, monitor, ui_name, dtype, registry_key, handle):
        super().__init__()
        self.monitor = monitor
        self.ui_name = ui_name
        self.dtype = dtype
        self.registry_key = registry_key
        self.handle = handle
        self.job_id = uuid.uuid4().hex
        self.device_identity = ui_name
        self.operation = "remove"
        self.lifecycle_generation = monitor._lifecycle_generation
        self.device_generation = monitor._reconnect_generations.get(ui_name, 0)
        self.cancel_event = threading.Event()
        self.state = "created"
        self.error = None

    def run(self):
        self.state = "running"
        print(
            f"[DEVICE MONITOR] device={self.ui_name} job={self.job_id} "
            f"event=WORKER_STARTED lifecycle_generation={self.lifecycle_generation} "
            f"device_generation={self.device_generation}", flush=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if self.monitor._remove_dead_listener(self.dtype):
                    break
            else:
                print(f"[DEVICE PNP] {self.ui_name} listener did not quiesce; handle retained", flush=True)
                self.state = "failed"
                self.error = "Listener did not quiesce within 5 seconds"
                return
            current = self.monitor.registry.get(self.registry_key)
            if current.handle is self.handle and current.connected:
                self.state = "superseded"
                return
            if self.registry_key == "psu":
                with self.monitor._psu_lock:
                    self.handle.close()
            elif self.registry_key == "dmm":
                with self.monitor._dmm_io_lock():
                    self.handle.close()
            elif self.registry_key == "oscilloscope":
                from devices.oscilloscope_connection import OSC_IO_LOCK, OSC_SESSION_LOCK
                with OSC_SESSION_LOCK:
                    with OSC_IO_LOCK:
                        self.handle.close()
        except Exception as exc:
            self.state = "failed"
            self.error = f"{type(exc).__name__}: {exc}"
            print(f"[DEVICE PNP] {self.ui_name} retired handle close failed: {exc}", flush=True)
        else:
            self.state = "finished"
        finally:
            print(
                f"[DEVICE MONITOR] device={self.ui_name} job={self.job_id} "
                f"event=WORKER_FINISHED state={self.state} error={self.error or ''}", flush=True,
            )

class DeviceMonitor(QObject):
    """
    Owns all device listener threads.
    Emits a single unified signal when any device disconnects.
    Safe to connect to GUI slots — signal crosses thread boundary automatically.
    """
    device_disconnected = pyqtSignal(str, str)   # (device_ui_name, message)
    device_reconnected  = pyqtSignal(str)         # (device_ui_name)
    shutdown_completed = pyqtSignal(bool, str)
    _timer_control_requested = pyqtSignal(str, object)

    # Maps DeviceType → display name used in EquipmentSelfCheckScreen cards
    DEVICE_UI_NAMES = {
        DeviceType.PSU:   "PSU (Power Supply)",
        DeviceType.OSC:   "Oscilloscope",
        DeviceType.DMM:   "DMM (Digital Multimeter)",
        DeviceType.AUDIO: "Audio Analyzer",
        DeviceType.MCU:   "Microcontroller",   # ← was "ISTJ" — must match the card's device key
    }
    # Hard-bound device identifiers from initial discovery
    DEVICE_IDENTIFIERS = {
        "PSU": {
            "vid_keywords": ["0x1AB1"],           # RIGOL VID in VISA resource string
            "pid_keywords": ["0x0E11"],           # DP800 series PID
            "idn_keywords": ["DP8", "RIGOL"],     # *IDN? response keywords
            "skip_asrl": True,                    # never on serial/COM ports
        },
        "DMM": {
            "vid_keywords": ["0x1AB1"],           # RIGOL VID
            "pid_keywords": ["0x0C94"],           # DM3000 series PID
            "idn_keywords": ["DM3", "RIGOL"],     # *IDN? response keywords
            "skip_asrl": True,
        },
        "OSC": {
            "vid_keywords": ["0x0699"],           # Tektronix VID
            "pid_keywords": ["0x03C4"],           # TBS1000 series PID
            "idn_keywords": ["TEKTRONIX", "TBS", "TEK"],  # *IDN? response keywords
            "skip_asrl": True,
        },
        "MCU": {
            "vid": 0x0483,                        # STM32 USB VID (integer for pyserial)
            "description_keywords": ["STM32", "ST-Link", "ISTJ", "USB Serial"],
            "skip_keywords": ["Bluetooth", "Wireless", "Intel", "Modem"],
            "baud": 115200,
        },
        "AUDIO": {
            "model_keywords": ["APx", "APx500", "APx525"],  # from connect_apx response
        },
    }

    def __init__(self, parent=None, *, registry=None):
        super().__init__(parent)
        self._listeners: list = []
        self._listeners_lock = threading.RLock()
        self._device_recovery_locks = {
            name: threading.RLock() for name in ("psu", "dmm", "oscilloscope")
        }
        self._psu_lock = threading.RLock()
        self._psu_recovery_rm = None
        self._retired_active_self_test_psu_handles = []
        self._invalidated_psu_owner_handles = ()
        self._dmm_recovery_rm = None
        self.registry = registry or InstrumentRegistry()
        # Only the application coordinator is authoritative for the relay
        # controller. Standalone monitors (including isolated screens/tests)
        # retain a private registry without replacing that owner.
        if registry is not None:
            STM32RelayController.register_session_registry(self.registry)
        self._self_test_resume_timer = False
        self._self_test_status_suppressed = False
        self._last_invalid_worker_sessions = set()
        self._abort_cleanup_pause_active = False
        self._abort_cleanup_pause_owned = False
        self._abort_ch3_restore_block = False
        self._timer_control_result = False
        self._pending_dmm_listener_handle = None
        self._pending_psu_listener_handle = None
        self._pending_audio_listener = False
        self._pending_reconnect_signal = set()
        self._worker = None
        self._psu_owner_signal_worker = None
        self._monitor = None   # set externally by main.py — not used internally                          # ref to ConnectionWorker
        self._shutdown_in_progress = False
        self._disconnected_devices: set = set()     # tracks what is currently down
        self._psu_ui_reconnected_pending = False
        self._psu_ui_disconnected_pending = False
        self._psu_reconnect_toast_emitted = False
        self._psu_reconnect_cycle_active = False
        self._mcu_reconnect_waiting_for_psu = False
        self._mcu_off_logged = False   # avoids re-printing "CH3 OFF, leaving it off" every 3s poll
        self._mcu_ch3_turned_on_at = None   # monotonic timestamp of the last genuine CH3 OFF→ON transition
        self._mcu_last_ch3_state = None     # last observed CH3 state, to detect the transition

        # While a self-test PRE-STEP owns CH3/ISTJ (_set_mcu_status is
        # called directly, bypassing the paused listener), suppress the
        # UI signal so the main Equipment Self Test dashboard doesn't
        # flicker Disconnected/Connected mid-test. Exactly one pending
        # transition is remembered and replayed once suppression lifts —
        # via resume_mcu_ui_signals() below — covering both a normal
        # test finish and an aborted/terminate()'d one.
        self._suppress_mcu_ui_signals = False
        self._mcu_ui_signal_pending = None   # None, or ("reconnected", None) / ("disconnected", reason)
        self._tracked_instance_ids = {}     # device UI name -> id(instance), set by _handback_oscilloscope()

        # APx reconnect guard: only ONE background reconnect may exist at a time.
        self._apx_reconnect_in_progress = False
        self._apx_reconnect_thread = None
        self._reconnect_jobs = {}
        self._removal_jobs = {}
        self._recovery_context = threading.local()
        self._lifecycle_generation = 0
        self._shutdown_pending = False
        self._shutdown_started_at = None
        self._shutdown_last_report_at = 0.0
        self._shutdown_error = ""
        self._shutdown_poll_timer = QTimer(self)
        self._shutdown_poll_timer.setInterval(100)
        self._shutdown_poll_timer.timeout.connect(self._poll_shutdown_workers)
        self._reconnect_generations = {name: 0 for name in self.DEVICE_UI_NAMES.values()}
        self._last_transition_at = {}
        self._windows_device_notifications = None
        self._pnp_notification_window = None
        self._deferred_pnp_events = []
        self._monitoring_active = False
        self._retry_attempts = {name: 0 for name in self.DEVICE_UI_NAMES.values()}
        self._retry_due = {name: 0.0 for name in self.DEVICE_UI_NAMES.values()}
        self._recovery_reasons = {name: "INITIAL_SCAN" for name in self.DEVICE_UI_NAMES.values()}
        self._no_recovery_log_at = 0.0
        self._retry_backoff_seconds = (1.0, 2.0, 3.0)
        self._apx_retry_backoff_seconds = (3.0, 7.0, 15.0, 30.0, 60.0)
        # This timer only schedules work. Hardware discovery and validation
        # run in one guarded background worker per device.
        self._reconnect_timer = QTimer(self)
        self._reconnect_timer.setInterval(500)
        self._reconnect_timer.timeout.connect(self._poll_reconnect)
        self._timer_control_requested.connect(
            self._control_reconnect_timer_on_owner, Qt.QueuedConnection
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    
    def handles_alive(self, worker) -> bool:
        def _ok(inst, lock=None):
            if inst is None:
                return False
            try:
                if lock is not None:
                    with lock:
                        return bool(inst.query("*IDN?"))
                return bool(inst.query("*IDN?"))
            except Exception:
                return False
        def _dmm_ok(inst):
            if inst is None:
                return False
            try:
                with self._dmm_io_lock():
                    return bool(inst.query("*IDN?"))
            except Exception as exc:
                print(f"[DMM VALIDATION] *IDN? failed: {exc}")
                return False
        return (_ok(getattr(worker, "psu_inst", None), self._psu_lock)
                and _dmm_ok(getattr(worker, "dmm_connection", None))
                and _ok(getattr(worker, "oscilloscope_connection", None)))

    def start_all(self, worker):
        """
        Pass the ConnectionWorker after discovery completes.
        Only starts a listener if the device was actually found.
        """
        if self._shutdown_pending:
            print("[DEVICE MONITOR] start rejected; shutdown workers are still active", flush=True)
            return False
        if self._shutdown_in_progress:
            self._lifecycle_generation += 1
            self._shutdown_in_progress = False
        self._worker = worker
        self._monitoring_active = True
        # Keep the PSU handle's lock stable across connection setup, monitor
        # listeners/recovery, and Test Selection shutdown. Older workers may
        # not expose one, so retain the monitor's existing lock in that case.
        worker_psu_lock = getattr(worker, "psu_lock", None)
        if (worker_psu_lock is not None
                and callable(getattr(worker_psu_lock, "acquire", None))
                and callable(getattr(worker_psu_lock, "release", None))):
            self._psu_lock = worker_psu_lock
        owner_signal = getattr(worker, "psu_session_changed", None)
        if (owner_signal is not None and self._psu_owner_signal_worker is not worker
                and callable(getattr(owner_signal, "connect", None))):
            owner_signal.connect(
                self._on_owner_psu_session_changed, Qt.DirectConnection
            )
            self._psu_owner_signal_worker = worker
        self.publish_worker_sessions(worker)
        status = worker.device_status

        from devices.apx_analyzer import APX_SESSION_OWNER
        apx_owner = APX_SESSION_OWNER.snapshot()
        apx_session = self.registry.get("audio_analyzer")
        status["Audio Analyzer"] = bool(
            status.get("Audio Analyzer", False)
            and apx_owner.valid and apx_owner.handle is not None
            and apx_session.connected and apx_session.handle is apx_owner.handle
        )
        if not status["Audio Analyzer"]:
            self._disconnected_devices.add("Audio Analyzer")
            self._retry_due["Audio Analyzer"] = time.monotonic()
            print(
                "[APX CONNECT] Connection phase blocked: automation session "
                "is not published by the authoritative session owner",
                flush=True,
            )

        if status.get("PSU (Power Supply)") and worker.psu_inst:
            self._start(PSUListener(worker.psu_inst, self._psu_lock, psu_owner=worker))

        if status.get("Oscilloscope") and worker.oscilloscope_connection:
            self._start(OscilloscopeListener(worker.oscilloscope_connection))

        if status.get("DMM (Digital Multimeter)") and worker.dmm_connection:
            self._start(self._new_dmm_listener(worker.dmm_connection))

        if status.get("Audio Analyzer"):
            self._start(AudioAnalyzerListener())

        # STM32 / ISTJ — open a fresh read-only serial handle for heartbeat
        if status.get("Microcontroller"):
            existing = self.registry.get("istj")
            ser = (existing.handle if existing.connected
                   and getattr(existing.handle, "is_open", False) else None)
            if ser is None:
                ser = self._open_stm32_serial()
            if ser:
                if existing.handle is not ser:
                    self.publish_istj_session(ser)
                self._ensure_mcu_listener(ser)
        for ui_name in self.DEVICE_UI_NAMES.values():
            if not status.get(ui_name, False):
                self._disconnected_devices.add(ui_name)
                self._retry_due[ui_name] = time.monotonic()
        self._reconnect_timer.start()

    def resume_equipment_monitoring(self, worker):
        """Resume live monitoring from published sessions without probing hardware."""
        if self._shutdown_pending:
            print("[DEVICE MONITOR] resume rejected; shutdown workers are still active", flush=True)
            return False
        if self._shutdown_in_progress:
            self._lifecycle_generation += 1
            self._shutdown_in_progress = False
        self._worker = worker
        worker_psu_lock = getattr(worker, "psu_lock", None)
        if (worker_psu_lock is not None
                and callable(getattr(worker_psu_lock, "acquire", None))
                and callable(getattr(worker_psu_lock, "release", None))):
            self._psu_lock = worker_psu_lock
        # A test screen can replace a recovery/session owner while the
        # monitor is paused. Rebind the surviving listener objects to the
        # exact owner and lock used by transactions before resuming polling.
        for listener in tuple(self._listeners):
            if listener.device_type in (DeviceType.PSU, DeviceType.MCU):
                listener.psu_owner = worker
                listener.psu_lock = self._psu_lock
        self._monitoring_active = True
        for key, ui_name in (
            ("psu", "PSU (Power Supply)"), ("audio_analyzer", "Audio Analyzer"),
            ("istj", "Microcontroller"), ("dmm", "DMM (Digital Multimeter)"),
            ("oscilloscope", "Oscilloscope"),
        ):
            session = self.registry.get(key)
            connected = bool(session.connected and session.handle is not None)
            if key == "audio_analyzer":
                from devices.apx_analyzer import APX_SESSION_OWNER
                apx_owner = APX_SESSION_OWNER.snapshot()
                connected = bool(
                    connected and apx_owner.valid and apx_owner.handle is session.handle
                )
            if key == "istj" and connected:
                connected = bool(getattr(session.handle, "is_open", False))
            worker.device_status[ui_name] = connected
            if key == "psu":
                worker.psu_inst = session.handle if connected else None
                if session.resource_manager is not None:
                    worker.resource_managers["psu"] = session.resource_manager
            elif key == "dmm":
                worker.dmm_connection = session.handle if connected else None
                if connected:
                    from core import dmm_reader
                    with self._dmm_io_lock():
                        dmm_reader._dmm = session.handle
            elif key == "oscilloscope":
                worker.oscilloscope_connection = session.handle if connected else None
            elif key == "istj":
                from core.stm32_commands import STM32RelayController
                if connected:
                    STM32RelayController._default_state_conn = session.handle
                    STM32RelayController._cached_port = getattr(session.handle, "port", None)
            if connected:
                self._disconnected_devices.discard(ui_name)
            else:
                self._disconnected_devices.add(ui_name)
                self._retry_due.setdefault(ui_name, time.monotonic())
        owner_signal = getattr(worker, "psu_session_changed", None)
        if (owner_signal is not None and self._psu_owner_signal_worker is not worker
                and callable(getattr(owner_signal, "connect", None))):
            owner_signal.connect(self._on_owner_psu_session_changed, Qt.DirectConnection)
            self._psu_owner_signal_worker = worker
        self._rebind_listeners_to_registry()
        if self._reconnect_timer is not None:
            self._invoke_timer_owner("_start_reconnect_timer_on_owner")
        print("[DEVICE MONITOR] resumed from registry snapshot; no discovery performed", flush=True)

    def pause_equipment_monitoring(self):
        """Quiesce Equipment-only recovery without retiring shared sessions.

        A reconnect strategy may already be doing VISA/serial work when the
        user leaves Equipment Self Check. Invalidate its lifecycle token
        before stopping the timer so it cannot publish a late replacement
        into the shared registry after navigation. The current sessions are
        deliberately left untouched and can be rebound on the next visit.
        """
        self._monitoring_active = False
        self._lifecycle_generation += 1
        for name in self._reconnect_generations:
            self._reconnect_generations[name] += 1
        if not self._invoke_timer_owner("_stop_reconnect_timer_on_owner"):
            return False
        for name, thread in tuple(self._reconnect_jobs.items()):
            thread.cancel_event.set()
            thread.requestInterruption()
            print(
                f"[DEVICE MONITOR] device={name} job={thread.job_id} "
                f"event=CANCEL_REQUESTED lifecycle_generation={self._lifecycle_generation} "
                "reason=equipment_navigation", flush=True,
            )
        return True

    def _ensure_mcu_listener(self, handle):
        current = next((lst for lst in self._listeners
                        if lst.device_type == DeviceType.MCU
                        and getattr(lst, "ser", None) is handle
                        and lst.isRunning()
                        and getattr(lst, "_running", False)), None)
        if current is not None:
            return True
        if not self._remove_dead_listener(DeviceType.MCU):
            return False
        return self._start(STM32Listener(
            handle, psu_inst=getattr(self._worker, "psu_inst", None),
            psu_lock=self._psu_lock, psu_owner=self._worker,
        ))

    def start_windows_device_notifications(self, window):
        """Subscribe to USB interface PnP changes for immediate transitions."""
        self._monitoring_active = True
        if sys.platform != "win32":
            return False
        if self._windows_device_notifications is not None:
            return True
        try:
            from PyQt5.QtCore import Qt
            from PyQt5.QtWidgets import QApplication, QWidget
            from devices.windows_device_notifications import WindowsUsbDeviceNotifications
            app = QApplication.instance()
            if app is None or window is None:
                return False
            # Keep a tiny hidden top-level HWND for the lifetime of the
            # application monitor. The dashboard itself can be destroyed on
            # navigation, so registering to its HWND would leave a stale sink.
            host = QWidget()
            host.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint)
            host.setAttribute(Qt.WA_DontShowOnScreen, True)
            hwnd = int(host.winId())
            bridge = WindowsUsbDeviceNotifications(app, hwnd, self)
            bridge.device_changed.connect(self.handle_usb_device_change, Qt.QueuedConnection)
            self._pnp_notification_window = host
            self._windows_device_notifications = bridge
            print("[DEVICE PNP] USB device-interface notifications registered", flush=True)
            return True
        except Exception as exc:
            print(f"[DEVICE PNP] notifications unavailable; instrument health listeners remain active: {exc}", flush=True)
            return False

    @pyqtSlot()
    def _stop_presence_monitoring_on_owner(self):
        """Stop Equipment Self Check monitoring and release its PnP hook."""
        self._monitoring_active = False
        apx_thread = self._apx_reconnect_thread
        if apx_thread is not None and apx_thread.isRunning():
            apx_thread.requestInterruption()
        self._reconnect_timer.stop()
        bridge = self._windows_device_notifications
        if bridge is not None:
            try:
                if bridge.close() is not True:
                    raise RuntimeError("Windows notification unregistration was not confirmed")
                self._windows_device_notifications = None
            except Exception as exc:
                print(f"[DEVICE PNP] notification shutdown failed: {exc}", flush=True)
                self._timer_control_result = False
                return
        host, self._pnp_notification_window = self._pnp_notification_window, None
        if host is not None:
            try:
                host.close()
                host.deleteLater()
            except Exception:
                pass
        self._timer_control_result = not self._reconnect_timer.isActive()

    @pyqtSlot(str, str, str, float)
    def handle_usb_device_change(self, action, device_key, device_path, event_timestamp=None):
        """Apply a matched Windows USB removal immediately or validate arrival asynchronously."""
        if self._shutdown_in_progress or self._shutdown_pending:
            return
        ui_name = {
            "PSU": "PSU (Power Supply)", "DMM": "DMM (Digital Multimeter)",
            "OSC": "Oscilloscope", "MCU": "Microcontroller",
        }.get(device_key)
        device_label = {"PSU": "PSU", "DMM": "DMM", "OSC": "Oscilloscope", "MCU": "ISTJ"}.get(device_key, device_key)
        event_timestamp = event_timestamp or time.perf_counter()
        if self._shutdown_in_progress:
            return
        if self._self_test_status_suppressed:
            self._deferred_pnp_events.append((action, device_key, device_path, event_timestamp))
            return
        if device_key not in ("UNKNOWN", "AUDIO"):
            print(f"[DEVICE LATENCY] device={ui_name or device_key} event={action.upper()} "
                  f"identity_matched_ms={(time.perf_counter()-event_timestamp)*1000:.1f}", flush=True)
        if device_key in ("AUDIO", "UNKNOWN"):
            # APx availability is checked by its existing listener; unknown
            # USB events must not query or rescan a healthy APx session.
            return
        if ui_name is None:
            return
        self._reconnect_generations[ui_name] = self._reconnect_generations.get(ui_name, 0) + 1
        if action == "removed":
            key = {"PSU (Power Supply)": "psu", "DMM (Digital Multimeter)": "dmm",
                   "Oscilloscope": "oscilloscope", "Microcontroller": "istj"}[ui_name]
            print(
                f"[USB DEVICE] device={device_label} event=REMOVAL_DETECTED "
                f"path={device_path}", flush=True,
            )
            entry = self.registry.get(key)
            # Advance the authoritative generation even when already marked
            # down. This invalidates any reconnect candidate opened before a
            # later remove/reinsert edge.
            if ui_name == "Microcontroller" and STM32RelayController._session_registry is self.registry:
                self.close_istj_session("Windows USB removal event")
            else:
                self.registry.mark_disconnected(
                    key, "Windows USB removal event", expected_generation=entry.generation,
                    clear_handle=(ui_name == "Microcontroller"),
                )
            print(
                f"[DEVICE STATE] device={device_label} state=DISCONNECTED source=PNP",
                flush=True,
            )
            if key in ("psu", "dmm", "oscilloscope") and entry.handle is not None:
                prior = self._removal_jobs.get(ui_name)
                if prior is None or not prior.isRunning():
                    dtype = {"psu": DeviceType.PSU, "dmm": DeviceType.DMM,
                             "oscilloscope": DeviceType.OSC}[key]
                    cleanup = _DeviceRemovalThread(self, ui_name, dtype, key, entry.handle)
                    self._removal_jobs[ui_name] = cleanup
                    cleanup.finished.connect(self._on_monitor_job_finished)
                    track_worker(cleanup, label=f"DeviceRemoval:{ui_name}",
                                 registry=self.registry, owner=self._worker)
                    cleanup.start()
            if self._worker is not None:
                self._worker.device_status[ui_name] = False
                if ui_name == "PSU (Power Supply)":
                    self._worker.psu_inst = None
                elif ui_name == "DMM (Digital Multimeter)":
                    self._worker.dmm_connection = None
                    try:
                        from core import dmm_reader
                        with dmm_reader._dmm_lock:
                            dmm_reader._dmm = None
                    except Exception as exc:
                        print(f"[DMM SESSION] compatibility reference clear failed: {exc}", flush=True)
                elif ui_name == "Oscilloscope":
                    self._worker.oscilloscope_connection = None
            was_down = ui_name in self._disconnected_devices
            self._disconnected_devices.add(ui_name)
            self._recovery_reasons[ui_name] = "USB_REMOVED"
            self._retry_due[ui_name] = time.monotonic()
            print(
                f"[DEVICE RECOVERY] device={device_label} event=RECOVERY_QUEUED source=PNP",
                flush=True,
            )
            self._last_transition_at[ui_name] = event_timestamp
            if not was_down and not self._self_test_status_suppressed:
                elapsed = (time.perf_counter() - event_timestamp) * 1000
                print(f"[DEVICE LATENCY] device={ui_name} event=USB_REMOVAL status_emitted_ms={elapsed:.1f}", flush=True)
                self.device_disconnected.emit(ui_name, "Windows confirmed USB device removal")
            return
        if action == "arrived":
            self._last_transition_at[ui_name] = event_timestamp
            print(f"[DEVICE LATENCY] device={ui_name} event=USB_ARRIVAL received; targeted validation queued", flush=True)
            if ui_name in self._disconnected_devices:
                registry_key = {
                    "PSU (Power Supply)": "psu", "DMM (Digital Multimeter)": "dmm",
                    "Oscilloscope": "oscilloscope", "Microcontroller": "istj",
                }[ui_name]
                current = self.registry.get(registry_key)
                self.registry.mark_disconnected(
                    registry_key, "USB arrival invalidated older recovery attempt",
                    expected_generation=current.generation,
                    clear_handle=(registry_key == "istj"),
                )
                self._retry_due[ui_name] = time.monotonic()
                self._recovery_reasons[ui_name] = "USB_ARRIVED"
                self._poll_reconnect()

    def _log_device_latency(self, ui_name, stage, stage_started=None):
        event_started = self._last_transition_at.get(ui_name)
        fields = [f"device={ui_name}", f"stage={stage}"]
        if stage_started is not None:
            fields.append(f"stage_ms={(time.perf_counter()-stage_started)*1000:.1f}")
        if event_started is not None:
            fields.append(f"total_ms={(time.perf_counter()-event_started)*1000:.1f}")
        print("[DEVICE LATENCY] " + " ".join(fields), flush=True)

    def _on_owner_psu_session_changed(self, handle, source):
        """Keep the existing application monitor bound to the owner's session."""
        worker = self._worker
        if worker is None:
            return
        if handle is None:
            self.mark_psu_session_disconnected(
                source, source=f"ConnectionWorker:{source or 'session update'}",
            )
            return
        manager = getattr(worker, "resource_managers", {}).get("psu")
        current = self.registry.get("psu")
        session = self.publish_psu_session(
            handle, resource_manager=manager,
            owner=current.resource_manager_owner or "ConnectionWorker",
            identity=(current.identity if current.handle is handle else None),
            announce=True,
        )
        if session is not None:
            print("[DEVICE RECOVERY] device=PSU event=REGISTRY_PUBLISHED", flush=True)
            # Existing PSU/MCU listeners are rebound synchronously by
            # publish_psu_session under the shared PSU lock. Do not create a
            # new QThread from this direct worker-thread signal callback.
            listeners = [lst for lst in tuple(self._listeners)
                         if lst.device_type in (DeviceType.PSU, DeviceType.MCU)
                         and lst.isRunning()]
            if all(getattr(lst, "psu_inst", None) is handle for lst in listeners):
                print("[DEVICE RECOVERY] device=PSU event=LISTENER_HANDOFF_COMPLETE", flush=True)
                print("[DEVICE RECOVERY] device=PSU event=RECONNECTED", flush=True)

    def publish_worker_sessions(self, worker=None):
        """Reconcile worker references with validated authoritative sessions.

        A connection worker can retain an old VISA wrapper after a monitor
        recovery has published a replacement.  In that case the registry is
        authoritative: validate its current handle and adopt it rather than
        dereferencing (or republishing) the stale worker reference.
        """
        worker = worker or self._worker
        if worker is None:
            self._last_invalid_worker_sessions = set()
            return set()
        managers = getattr(worker, "resource_managers", {})
        dmm_lock = self._dmm_io_lock()
        try:
            from devices import power_supply as psu_module
            psu_rm = managers.get("psu", getattr(psu_module, "_rm", None))
        except Exception:
            psu_rm = managers.get("psu")
        invalid_sessions = set()
        ui_names = {
            "psu": "PSU (Power Supply)",
            "dmm": "DMM (Digital Multimeter)",
            "oscilloscope": "Oscilloscope",
        }
        for key, attr, rm, owner, lock in (
            ("psu", "psu_inst", psu_rm, "devices.power_supply", self._psu_lock),
            ("dmm", "dmm_connection", managers.get("shared_scan"), "ConnectionWorker VISA scan", dmm_lock),
            ("oscilloscope", "oscilloscope_connection", managers.get("shared_scan"), "ConnectionWorker VISA scan", None),
        ):
            handle = getattr(worker, attr, None)
            current = self.registry.get(key)
            if (key == "psu" and handle is not None and not current.connected
                    and any(handle is retired
                            for retired in self._invalidated_psu_owner_handles)):
                # A disconnected registry is authoritative. Never promote the
                # exact wrapper retired by an earlier PSU disconnect merely
                # because ConnectionWorker retained a compatibility reference.
                worker.psu_inst = None
                if hasattr(worker, "psu_session_valid"):
                    worker.psu_session_valid = False
                status = getattr(worker, "device_status", None)
                if isinstance(status, dict):
                    status[ui_names[key]] = False
                invalid_sessions.add(key)
                crash_event(
                    "WORKER_STALE_SESSION_REJECTED",
                    registry=self.registry, resource_key="psu",
                    resource_generation=current.generation,
                    stale_worker_handle_id=hex(id(handle)),
                    owner_generation=getattr(worker, "psu_session_generation", None),
                )
                continue
            if current.connected and current.handle is not None:
                # Probe the actual VISA session while holding its owner lock.
                # For scope, preserve the established SESSION -> I/O lock order.
                try:
                    if key == "oscilloscope":
                        from devices.oscilloscope_connection import OSC_IO_LOCK, OSC_SESSION_LOCK
                        with OSC_SESSION_LOCK:
                            with OSC_IO_LOCK:
                                resource_name = getattr(current.handle, "resource_name", None)
                    else:
                        with (lock or dmm_lock):
                            resource_name = getattr(current.handle, "resource_name", None)
                except Exception as exc:
                    if type(exc).__name__ != "InvalidSession":
                        self._log_worker_session_validation_failure(
                            key, attr, handle, current, rm, exc,
                        )
                        raise
                    self._log_worker_session_validation_failure(
                        key, attr, current.handle, current, current.resource_manager, exc,
                    )
                    invalidated = self.registry.mark_disconnected(
                        key, f"Invalid VISA session: {exc}",
                        expected_generation=current.generation,
                        clear_handle=True,
                    )
                    setattr(worker, attr, None)
                    status = getattr(worker, "device_status", None)
                    if isinstance(status, dict):
                        status[ui_names[key]] = False
                    if key == "psu" and hasattr(worker, "psu_session_valid"):
                        worker.psu_session_valid = False
                        if invalidated is not None:
                            worker.psu_session_generation = invalidated.generation
                            self._invalidated_psu_owner_handles = tuple(
                                candidate for candidate in (current.handle, handle)
                                if candidate is not None
                            )
                    elif key == "dmm":
                        try:
                            from core import dmm_reader
                            with dmm_lock:
                                if getattr(dmm_reader, "_dmm", None) is current.handle:
                                    dmm_reader._dmm = None
                        except Exception as compat_exc:
                            print(f"[DMM SESSION] invalid-session reference clear failed: {compat_exc}", flush=True)
                    invalid_sessions.add(key)
                    self._mark_worker_session_disconnected(key, ui_names[key], exc)
                    continue

                if handle is not current.handle:
                    stale_handle_id = hex(id(handle)) if handle is not None else None
                    if key == "psu":
                        # ConnectionWorker owns the live PSU transaction
                        # fields as well as the Python handle. Keep that owner
                        # coherent with a replacement already validated and
                        # published in the registry without emitting a second
                        # publication event or restarting listeners.
                        with self._psu_lock:
                            worker.psu_inst = current.handle
                            worker.psu_session_valid = True
                            worker.psu_session_generation = current.generation
                            worker.psu_connection = current.resource_name
                            worker._psu_shutdown_verified_off = False
                            worker._psu_shutdown_unverified = False
                            if current.identity:
                                worker.psu_identity = current.identity
                            if current.resource_manager is not None:
                                managers["psu"] = current.resource_manager
                    else:
                        setattr(worker, attr, current.handle)
                        if key == "dmm":
                            try:
                                from core import dmm_reader
                                with dmm_lock:
                                    dmm_reader._dmm = current.handle
                            except Exception as compat_exc:
                                print(f"[DMM SESSION] authoritative handle handoff failed: {compat_exc}", flush=True)
                    status = getattr(worker, "device_status", None)
                    if isinstance(status, dict):
                        status[ui_names[key]] = True
                    crash_event(
                        "WORKER_STALE_SESSION_REPLACED_BY_REGISTRY",
                        registry=self.registry,
                        resource_key=key,
                        resource_generation=current.generation,
                        stale_worker_handle_id=stale_handle_id,
                        authoritative_handle_id=hex(id(current.handle)),
                        resource_manager_id=(hex(id(current.resource_manager))
                                             if current.resource_manager is not None else None),
                        resource_manager_owner=current.resource_manager_owner,
                        validated_resource_name=resource_name,
                    )
                else:
                    crash_event(
                        "WORKER_SESSION_REUSE",
                        registry=self.registry,
                        resource_key=key,
                        resource_generation=current.generation,
                        handle_id=hex(id(handle)),
                        resource_manager_id=(hex(id(current.resource_manager))
                                             if current.resource_manager is not None else None),
                        resource_manager_owner=current.resource_manager_owner,
                    )
                continue

            if handle is None:
                continue
            identity = (current.identity if handle is current.handle
                        else getattr(worker, "device_identities", {}).get(key))
            if handle is current.handle and current.resource_manager is not None:
                rm = current.resource_manager
                owner = current.resource_manager_owner or owner
            try:
                if key == "oscilloscope":
                    from devices.oscilloscope_connection import OSC_IO_LOCK, OSC_SESSION_LOCK
                    with OSC_SESSION_LOCK:
                        with OSC_IO_LOCK:
                            resource_name = getattr(handle, "resource_name", None)
                else:
                    with (lock or dmm_lock):
                        resource_name = getattr(handle, "resource_name", None)
            except Exception as exc:
                if type(exc).__name__ != "InvalidSession":
                    self._log_worker_session_validation_failure(
                        key, attr, handle, current, rm, exc,
                    )
                    raise
                self._log_worker_session_validation_failure(
                    key, attr, handle, current, rm, exc,
                )
                invalidated = self.registry.mark_disconnected(
                    key, f"Invalid VISA session: {exc}",
                    expected_generation=current.generation,
                    clear_handle=True,
                )
                setattr(worker, attr, None)
                if key == "psu" and invalidated is not None:
                    worker.psu_session_valid = False
                    worker.psu_session_generation = invalidated.generation
                    self._invalidated_psu_owner_handles = (handle,)
                status = getattr(worker, "device_status", None)
                if isinstance(status, dict):
                    status[ui_names[key]] = False
                invalid_sessions.add(key)
                self._mark_worker_session_disconnected(key, ui_names[key], exc)
                continue
            if key == "psu":
                self.publish_psu_session(
                    handle, resource_manager=rm, owner=owner,
                    identity=identity, announce=False,
                    expected_generation=current.generation,
                    resource_name=resource_name,
                )
            elif key == "dmm":
                with dmm_lock:
                    self.registry.publish(
                        key, handle,
                        resource_name=resource_name,
                        identity=identity,
                        resource_manager=rm,
                        resource_manager_owner=owner,
                        io_lock=lock,
                    )
            else:
                self.registry.publish(
                    key, handle,
                    resource_name=resource_name,
                    identity=identity,
                    resource_manager=rm,
                    resource_manager_owner=owner,
                    io_lock=lock,
                )
        # APxSessionOwner publishes after validated initial connection or
        # recovery. Rebinding here could republish a stale owner handle after
        # the registry has already recorded a real disconnect.
        ser = getattr(STM32RelayController, "_default_state_conn", None)
        if ser is not None and not getattr(ser, "is_open", False):
            ser = None
        if ser is not None:
            self.publish_istj_session(ser)
        else:
            self.registry.mark_disconnected("istj", "No open ISTJ serial session", clear_handle=True)
        self._last_invalid_worker_sessions = invalid_sessions
        return set(invalid_sessions)

    def _mark_worker_session_disconnected(self, key, ui_name, exc):
        was_down = ui_name in self._disconnected_devices
        self._disconnected_devices.add(ui_name)
        self._recovery_reasons[ui_name] = "SESSION_UNHEALTHY"
        self._retry_due[ui_name] = time.monotonic()
        if not was_down:
            self._reconnect_generations[ui_name] = self._reconnect_generations.get(ui_name, 0) + 1
            self._last_transition_at[ui_name] = time.perf_counter()
            self.device_disconnected.emit(ui_name, f"Invalid VISA session: {exc}")

    def _log_worker_session_validation_failure(self, key, attr, handle, current, rm, exc):
        import traceback
        crash_event(
            "WORKER_SESSION_METADATA_ACCESS_FAILED",
            registry=self.registry,
            resource_key=key,
            operation="validate_visa_session",
            worker_attribute=attr,
            worker_handle_id=hex(id(handle)) if handle is not None else None,
            registry_generation=current.generation,
            registry_handle_id=hex(id(current.handle)) if current.handle is not None else None,
            registry_resource_manager_id=(hex(id(current.resource_manager))
                                          if current.resource_manager is not None else None),
            candidate_resource_manager_id=hex(id(rm)) if rm is not None else None,
            resource_manager_owner=current.resource_manager_owner,
            exception_type=type(exc).__name__,
            exception_message=str(exc),
            traceback=traceback.format_exc(),
        )

    def publish_session(self, key, handle, **metadata):
        """Publish a validated replacement from a targeted recovery path."""
        job = getattr(self._recovery_context, "job", None)
        if job is None:
            return self.registry.publish(key, handle, **metadata)
        if not self._reconnect_job_is_current(job):
            print(
                f"[DEVICE MONITOR] device={job.ui_name} job={job.job_id} "
                "event=PUBLICATION_REJECTED reason=stale_or_cancelled", flush=True,
            )
            return None
        metadata["expected_generation"] = job.registry_generation
        return self.registry.publish(key, handle, **metadata)

    @staticmethod
    def _registry_key_for_ui(ui_name):
        return {
            "PSU (Power Supply)": "psu", "Oscilloscope": "oscilloscope",
            "DMM (Digital Multimeter)": "dmm", "Audio Analyzer": "audio_analyzer",
            "Microcontroller": "istj",
        }[ui_name]

    def _reconnect_job_is_current(self, job):
        return bool(
            not self._shutdown_in_progress
            and self._lifecycle_generation == job.lifecycle_generation
            and not job.cancel_event.is_set()
            and self._reconnect_generations.get(job.ui_name) == job.device_generation
            and self._reconnect_jobs.get(job.ui_name) is job
        )

    def _recovery_cancelled(self):
        job = getattr(self._recovery_context, "job", None)
        return job is not None and not self._reconnect_job_is_current(job)

    @property
    def shutdown_pending(self):
        return bool(self._shutdown_pending)

    def publish_istj_session(self, handle, *, expected_generation=None):
        """Publish the controller's validated shared serial handle centrally."""
        if handle is None or not getattr(handle, "is_open", False):
            return None
        job = getattr(self._recovery_context, "job", None)
        if job is not None:
            if not self._reconnect_job_is_current(job):
                print(
                    f"[DEVICE MONITOR] device={job.ui_name} job={job.job_id} "
                    "event=PUBLICATION_REJECTED reason=stale_or_cancelled", flush=True,
                )
                return None
            expected_generation = job.registry_generation
        if STM32RelayController._session_registry is self.registry:
            # The relay controller serializes publication with every ISTJ
            # transaction and updates its compatibility mirrors atomically.
            session = STM32RelayController.publish_validated_connection(
                handle, getattr(handle, "port", None), expected_generation,
            )
        else:
            session = self.registry.publish(
                "istj", handle,
                resource_name=getattr(handle, "port", None),
                identity="ISTJ/STM32 serial",
                resource_manager_owner="pyserial",
                expected_generation=expected_generation,
            )
        if not session:
            return None
        session = self.registry.get("istj")
        if session is None or session.handle is not handle or not session.connected:
            return None
        if self._worker is not None:
            status = getattr(self._worker, "device_status", None)
            if isinstance(status, dict):
                status["Microcontroller"] = True
        return session

    def close_istj_session(self, error="ISTJ connection closed"):
        """Close and invalidate the shared ISTJ handle through its owner."""
        return STM32RelayController.close_published_connection(error)

    def publish_psu_session(self, handle, resource_manager=None, owner=None,
                            identity=None, announce=True,
                            expected_generation=None, resource_name=None):
        """Publish a recovered PSU and rebind paused PSU consumers atomically."""
        current = self.registry.get("psu")
        job = getattr(self._recovery_context, "job", None)
        if job is not None:
            if not self._reconnect_job_is_current(job):
                print(
                    f"[DEVICE MONITOR] device={job.ui_name} job={job.job_id} "
                    "event=PUBLICATION_REJECTED reason=stale_or_cancelled", flush=True,
                )
                return None
            expected_generation = job.registry_generation
        manager = resource_manager or current.resource_manager
        manager_owner = owner or current.resource_manager_owner
        if handle is not None and resource_name is None:
            try:
                resource_name = getattr(handle, "resource_name", None)
            except Exception as exc:
                print(
                    f"[DEVICE MONITOR] PSU publication rejected: candidate session "
                    f"could not be validated ({type(exc).__name__}: {exc})",
                    flush=True,
                )
                return None
        with self._psu_lock:
            was_disconnected = "PSU (Power Supply)" in self._disconnected_devices
            session = self.registry.publish(
                "psu", handle,
                resource_name=resource_name or current.resource_name,
                identity=identity or current.identity,
                resource_manager=manager,
                resource_manager_owner=manager_owner,
                io_lock=self._psu_lock,
                expected_generation=expected_generation,
            )
            if session is None:
                # A generation mismatch means another publisher owns the
                # authoritative session. Rebind compatibility consumers to
                # that winner while still under the shared PSU lock.
                winner = self.registry.get("psu")
                winning_handle = winner.handle if winner.connected else None
                if winner.connected:
                    self._disconnected_devices.discard("PSU (Power Supply)")
                    self._invalidated_psu_owner_handles = ()
                else:
                    self._disconnected_devices.add("PSU (Power Supply)")
                if self._worker is not None:
                    self._worker.psu_inst = winning_handle
                    self._worker.psu_session_valid = bool(winner.connected)
                    self._worker.psu_session_generation = winner.generation
                    if winner.resource_name:
                        self._worker.psu_connection = winner.resource_name
                    if winner.identity:
                        self._worker.psu_identity = winner.identity
                    status = getattr(self._worker, "device_status", None)
                    if isinstance(status, dict):
                        status["PSU (Power Supply)"] = winner.connected
                    managers = getattr(self._worker, "resource_managers", None)
                    if isinstance(managers, dict) and winner.resource_manager is not None:
                        managers["psu"] = winner.resource_manager
                for listener in tuple(self._listeners):
                    if listener.device_type in (DeviceType.PSU, DeviceType.MCU):
                        listener.psu_inst = winning_handle
                        listener.psu_lock = self._psu_lock
                        if listener.device_type == DeviceType.PSU:
                            listener.registry_generation = winner.generation
                return None
            self._disconnected_devices.discard("PSU (Power Supply)")
            if handle is not None:
                self._invalidated_psu_owner_handles = ()
            if self._worker is not None:
                self._worker.psu_inst = handle
                self._worker.psu_session_valid = True
                self._worker.psu_session_generation = session.generation
                if session.resource_name:
                    self._worker.psu_connection = session.resource_name
                if session.identity:
                    self._worker.psu_identity = session.identity
                managers = getattr(self._worker, "resource_managers", None)
                if isinstance(managers, dict) and manager is not None:
                    managers["psu"] = manager
                status = getattr(self._worker, "device_status", None)
                if isinstance(status, dict):
                    status["PSU (Power Supply)"] = True
            # STM32Listener also polls CH3 through the PSU handle. All
            # listeners are quiesced during Equipment Self Test handoff.
            for listener in tuple(self._listeners):
                if listener.device_type in (DeviceType.PSU, DeviceType.MCU):
                    listener.psu_inst = handle
                    listener.psu_lock = self._psu_lock
                    if listener.device_type == DeviceType.PSU:
                        listener.registry_generation = session.generation
        if was_disconnected and announce:
            if self._self_test_status_suppressed:
                self._psu_ui_reconnected_pending = True
                self._psu_ui_disconnected_pending = False
            else:
                self.device_reconnected.emit("PSU (Power Supply)")
        return session

    def mark_psu_session_disconnected(self, error=None, *, expected_generation=None,
                                      source="DeviceMonitor"):
        """Retire only the PSU registry entry and its PSU consumers."""
        with self._psu_lock:
            ui_name = "PSU (Power Supply)"
            was_disconnected = ui_name in self._disconnected_devices
            owner_handle = getattr(self._worker, "psu_inst", None) if self._worker is not None else None
            previous = self.registry.get("psu")
            registry_handle = previous.handle
            retired = self.registry.mark_disconnected(
                "psu", error, expected_generation=expected_generation,
                clear_handle=True, source=source,
            )
            # A stale failure callback must never clear a newer publication.
            if retired is None:
                return None
            self._psu_reconnect_toast_emitted = False
            self._psu_reconnect_cycle_active = True
            self._mcu_reconnect_waiting_for_psu = False
            self._invalidated_psu_owner_handles = tuple(
                handle for handle in (registry_handle, owner_handle)
                if handle is not None
            )
            self._disconnected_devices.add(ui_name)
            if self._worker is not None:
                self._worker.psu_inst = None
                self._worker.psu_session_valid = False
                self._worker.psu_session_generation = retired.generation
                status = getattr(self._worker, "device_status", None)
                if isinstance(status, dict):
                    status["PSU (Power Supply)"] = False
            for listener in tuple(self._listeners):
                if listener.device_type in (DeviceType.PSU, DeviceType.MCU):
                    listener.psu_inst = None
        if not was_disconnected and not self._self_test_status_suppressed:
            self.device_disconnected.emit(ui_name, error or "PSU disconnected")
        elif not was_disconnected and self._self_test_status_suppressed:
            self._psu_ui_disconnected_pending = True
        return retired

    @staticmethod
    def _dmm_io_lock():
        from core import dmm_reader
        return dmm_reader._dmm_lock

    def _new_dmm_listener(self, handle):
        return DMMListener(
            handle, self._dmm_io_lock(),
            session_provider=lambda: self.registry.get("dmm"),
        )

    def publish_run_all_dmm_session(
        self, handle, *, expected_generation, resource_manager=None,
        identity=None, error=None,
    ):
        """Atomically update Run All's registry and compatibility references.

        Caller holds the DMM I/O lock. Lock order is DMM I/O lock then the
        registry's short-lived internal lock; registry code never acquires
        the DMM lock and no VISA I/O occurs while the registry lock is held.
        """
        current = self.registry.get("dmm")
        if handle is None:
            updated = self.registry.mark_disconnected(
                "dmm", error or "DMM unavailable",
                expected_generation=expected_generation, clear_handle=True,
            )
        else:
            updated = self.registry.publish(
                "dmm", handle,
                resource_name=getattr(handle, "resource_name", None),
                identity=identity,
                resource_manager=resource_manager or current.resource_manager,
                resource_manager_owner=(
                    current.resource_manager_owner
                    if (resource_manager or current.resource_manager)
                    is current.resource_manager
                    else "Run All DMM recovery"
                ),
                io_lock=self._dmm_io_lock(),
                expected_generation=expected_generation,
            )
        if updated is None:
            current = self.registry.get("dmm")
            if self._worker is not None:
                self._worker.dmm_connection = current.handle if current.connected else None
                self._worker.device_status["DMM (Digital Multimeter)"] = current.connected
            return None
        if self._worker is not None:
            self._worker.dmm_connection = updated.handle if updated.connected else None
            self._worker.device_status["DMM (Digital Multimeter)"] = updated.connected
        if updated.connected:
            self._disconnected_devices.discard("DMM (Digital Multimeter)")
        else:
            self._disconnected_devices.add("DMM (Digital Multimeter)")
        return updated

    def dmm_listener_diagnostics(self):
        return [
            {
                "handle_id": id(getattr(listener, "resource", None)),
                "running": listener.isRunning(),
                "polling": bool(getattr(listener, "_polling", False)),
                "paused": bool(getattr(listener, "_paused", False)),
                "stopping": not bool(getattr(listener, "_running", False)),
            }
            for listener in tuple(self._listeners)
            if listener.device_type == DeviceType.DMM
        ]

    @pyqtSlot()
    def _stop_reconnect_timer_on_owner(self):
        self._self_test_resume_timer = self._reconnect_timer.isActive()
        self._reconnect_timer.stop()
        self._timer_control_result = not self._reconnect_timer.isActive()

    @pyqtSlot()
    def _start_reconnect_timer_on_owner(self):
        self._reconnect_timer.start()
        self._timer_control_result = self._reconnect_timer.isActive()

    @pyqtSlot(str, object)
    def _control_reconnect_timer_on_owner(self, action, acknowledgement):
        try:
            if action in ("_stop_reconnect_timer_on_owner", "_stop_presence_monitoring_on_owner"):
                getattr(self, action)()
            elif action == "_start_reconnect_timer_on_owner":
                self._start_reconnect_timer_on_owner()
        finally:
            acknowledgement.set()

    def _invoke_timer_owner(self, slot_name):
        self._timer_control_result = False
        if QThread.currentThread() == self.thread():
            getattr(self, slot_name)()
        else:
            acknowledgement = threading.Event()
            self._timer_control_requested.emit(
                slot_name,
                acknowledgement,
            )
            if not acknowledgement.wait(5.0):
                print(f"[DEVICE MONITOR] Timed out waiting for GUI timer operation {slot_name}")
                return False
        return bool(self._timer_control_result)

    def pause_for_self_test(self, abort_event=None) -> bool:
        """Stop monitor polling and wait for active listener I/O to finish."""
        self._last_invalid_worker_sessions = set()
        if self._self_test_status_suppressed:
            return True
        self._self_test_status_suppressed = True
        self._suppress_mcu_ui_signals = True
        # BlockingQueuedConnection forms a barrier behind any reconnect slot
        # already running on the timer's owner thread. The slot records and
        # verifies timer state before this worker continues.
        if not self._invoke_timer_owner("_stop_reconnect_timer_on_owner"):
            self._self_test_status_suppressed = False
            self._suppress_mcu_ui_signals = False
            return False
        for listener in tuple(self._listeners):
            try:
                if not listener.pause(timeout=10.0, abort_event=abort_event):
                    # A partial quiesce must not strand monitoring. The Run
                    # All worker will report the failed handoff and exit.
                    self.resume_after_self_test()
                    return False
            except Exception:
                self.resume_after_self_test()
                return False
        try:
            self.publish_worker_sessions()
        except Exception:
            # Keep monitoring recoverable if session validation itself fails
            # unexpectedly. The caller reports the failed quiesce; no hardware
            # command is issued from this path.
            self.resume_after_self_test()
            return False
        return True

    def pause_for_abort_cleanup(self) -> bool:
        """Quiesce app-wide recovery before screen abort cleanup starts."""
        self._abort_ch3_restore_block = True
        self._abort_cleanup_pause_active = True
        if self._self_test_status_suppressed:
            self._abort_cleanup_pause_owned = False
            return True
        if not self.pause_for_self_test():
            self._abort_cleanup_pause_active = False
            self.resume_after_self_test()
            return False
        self._abort_cleanup_pause_owned = True
        return True

    def request_abort_cleanup_hold(self):
        """Block output restoration synchronously at the confirmed abort edge."""
        self._abort_ch3_restore_block = True
        self._abort_cleanup_pause_active = True

    def resume_after_abort_cleanup(self):
        """Resume monitoring after safe abort cleanup; keep CH3 restoration blocked."""
        if not self._abort_cleanup_pause_active:
            return
        owned_pause = self._abort_cleanup_pause_owned
        self._abort_cleanup_pause_owned = False
        self._abort_cleanup_pause_active = False
        if owned_pause:
            self.resume_after_self_test()

    def allow_ch3_recovery_after_new_test(self):
        """A new test explicitly re-enables MCU CH3 recovery."""
        self._abort_ch3_restore_block = False

    def block_ch3_recovery_until_new_test(self):
        """Keep MCU recovery from powering CH3 after a failed test startup."""
        self._abort_ch3_restore_block = True

    def note_ch3_output_state(self, state: str):
        """Seed recovery bookkeeping from an authoritative CH3 readback."""
        normalized = str(state).strip().upper()
        if normalized in ("1", "ON"):
            self._mcu_last_ch3_state = "ON"
            # Startup has already completed its ISTJ synchronization, so the
            # monitor need not repeat the CH3 boot grace before its next poll.
            self._mcu_ch3_turned_on_at = time.monotonic() - 5.0
            self._mcu_off_logged = False
        elif normalized in ("0", "OFF"):
            self._mcu_last_ch3_state = "OFF"
            self._mcu_ch3_turned_on_at = None

    def resume_after_self_test(self):
        """Resume paused listeners and refresh cards from registry state."""
        if self._abort_cleanup_pause_active:
            return
        self._rebind_listeners_to_registry()
        for listener in tuple(self._listeners):
            if listener.device_type == DeviceType.DMM:
                session = self.registry.get("dmm")
                if (not session.connected
                        or getattr(listener, "resource", None) is not session.handle
                        or not getattr(listener, "_running", False)):
                    continue
            try:
                listener.resume()
            except Exception:
                pass
        self._suppress_mcu_ui_signals = False
        self._self_test_status_suppressed = False
        if self._psu_ui_reconnected_pending:
            self.device_reconnected.emit("PSU (Power Supply)")
        elif self._psu_ui_disconnected_pending:
            self.device_disconnected.emit(
                "PSU (Power Supply)", self.registry.get("psu").last_error or "PSU disconnected",
            )
        self._psu_ui_reconnected_pending = False
        self._psu_ui_disconnected_pending = False
        # A predecessor may have finished while suppression was still set;
        # retry binding now that its finished callback may start replacements.
        self._rebind_listeners_to_registry()
        if self._self_test_resume_timer:
            self._invoke_timer_owner("_start_reconnect_timer_on_owner")
        self._self_test_resume_timer = False
        if self._worker is not None:
            for key, entry in self.registry.snapshot().items():
                ui_name = {
                    "psu": "PSU (Power Supply)",
                    "dmm": "DMM (Digital Multimeter)",
                    "oscilloscope": "Oscilloscope",
                    "audio_analyzer": "Audio Analyzer",
                    "istj": "Microcontroller",
                }[key]
                self._worker.device_status[ui_name] = entry.connected
                if key == "istj":
                    continue
                if entry.connected and ui_name in self._disconnected_devices:
                    self._disconnected_devices.discard(ui_name)
                    self.device_reconnected.emit(ui_name)
                elif not entry.connected and ui_name not in self._disconnected_devices:
                    self._disconnected_devices.add(ui_name)
                    self._recovery_reasons[ui_name] = "SESSION_UNHEALTHY"
                    self._retry_due[ui_name] = time.monotonic()
                    self.device_disconnected.emit(ui_name, entry.last_error or "Device disconnected")
        self.resume_mcu_ui_signals()
        deferred, self._deferred_pnp_events = self._deferred_pnp_events, []
        for event in deferred:
            self.handle_usb_device_change(*event)

    def _rebind_listeners_to_registry(self):
        """Ensure resumed listeners point at the currently published sessions."""
        if self._worker is None:
            return
        entries = self.registry.snapshot()
        specs = (
            ("psu", DeviceType.PSU, lambda h: PSUListener(
                h, self._psu_lock, psu_owner=self._worker,
            ), "psu_inst"),
            ("dmm", DeviceType.DMM, DMMListener, "resource"),
            ("oscilloscope", DeviceType.OSC, OscilloscopeListener, "resource"),
            ("istj", DeviceType.MCU,
             lambda h: STM32Listener(
                 h, psu_inst=self._worker.psu_inst, psu_lock=self._psu_lock,
                 psu_owner=self._worker,
             ), "ser"),
        )
        for key, dtype, factory, attr in specs:
            handle = entries[key].handle if entries[key].connected else None
            if handle is None:
                if key == "dmm":
                    self._remove_dead_listener(DeviceType.DMM)
                else:
                    self._remove_dead_listener(dtype)
                continue
            if key == "dmm":
                self._ensure_dmm_listener(handle)
                continue
            if key == "psu":
                self._ensure_psu_listener(handle)
                continue
            current = next((lst for lst in self._listeners
                            if lst.device_type == dtype and getattr(lst, attr, None) is handle
                            and lst.isRunning()), None)
            if current is not None:
                continue
            self._remove_dead_listener(dtype)
            self._start(factory(handle))
        audio = entries["audio_analyzer"]
        if audio.connected and not any(
                lst.device_type == DeviceType.AUDIO and lst.isRunning()
                for lst in self._listeners):
            self._remove_dead_listener(DeviceType.AUDIO)
            self._start(AudioAnalyzerListener())

    def stop_all(self):
        """Request shutdown and finish it asynchronously on the monitor thread.

        No GUI caller waits for vendor I/O. Running jobs and listeners stay
        strongly referenced until their actual QThread ``finished`` signal.
        """
        if self._shutdown_pending:
            return False
        if self._shutdown_in_progress:
            return True
        self._shutdown_in_progress = True
        self._shutdown_pending = True
        self._shutdown_started_at = time.monotonic()
        self._shutdown_last_report_at = self._shutdown_started_at
        self._shutdown_error = ""
        self._lifecycle_generation += 1
        self._monitoring_active = False
        print(
            f"[DEVICE MONITOR] event=SHUTDOWN_STARTED generation={self._lifecycle_generation}",
            flush=True,
        )
        for name in self._reconnect_generations:
            self._reconnect_generations[name] += 1
        # Invalidate in-flight registry CAS operations without changing the
        # current owners or closing any shared session.
        for key in self.registry.KEYS:
            self.registry.advance_generation(key)
        self._reconnect_timer.stop()
        for name, thread in tuple(self._reconnect_jobs.items()):
            thread.cancel_event.set()
            thread.requestInterruption()
            print(
                f"[DEVICE MONITOR] device={name} job={thread.job_id} "
                f"event=CANCEL_REQUESTED lifecycle_generation={self._lifecycle_generation}",
                flush=True,
            )
        apx_thread = self._apx_reconnect_thread
        if apx_thread is not None and apx_thread.isRunning():
            apx_thread.requestInterruption()
            print("[DEVICE MONITOR] device=Audio Analyzer event=CANCEL_REQUESTED operation=APx reconnect", flush=True)
        # A removal worker owns retirement of a detached handle; let it finish
        # that ownership-safe cleanup instead of abandoning it mid-close.
        for thread in tuple(self._removal_jobs.values()):
            thread.cancel_event.set()
            thread.requestInterruption()
        for listener in tuple(self._listeners):
            print(f"[DEVICE MONITOR] device={listener.device_type} event=CANCEL_REQUESTED operation=listener", flush=True)
            listener.stop()
        self._disconnected_devices.clear()
        self._shutdown_poll_timer.start()
        self._poll_shutdown_workers()
        return True

    def _poll_shutdown_workers(self):
        if not self._shutdown_pending:
            self._shutdown_poll_timer.stop()
            return
        # PnP unregister failure is retained and retried. Keep its HWND alive
        # until the native registration is confirmed released.
        bridge = self._windows_device_notifications
        if bridge is not None:
            try:
                if bridge.close() is True:
                    self._windows_device_notifications = None
                else:
                    self._shutdown_error = "Windows device notification unregistration is pending"
            except Exception as exc:
                self._shutdown_error = f"Windows device notification unregistration failed: {exc}"
        if self._windows_device_notifications is None and self._pnp_notification_window is not None:
            host = self._pnp_notification_window
            try:
                host.close()
                host.deleteLater()
                self._pnp_notification_window = None
            except Exception as exc:
                self._shutdown_error = f"PnP notification host release failed: {exc}"

        active = []
        for name, worker in tuple(self._reconnect_jobs.items()):
            # Keep it registered until its finished signal callback removes it.
            active.append((name, worker.operation, worker.job_id))
        for name, worker in tuple(self._removal_jobs.items()):
            active.append((name, worker.operation, worker.job_id))
        apx_thread = self._apx_reconnect_thread
        if apx_thread is not None:
            active.append(("Audio Analyzer", "APx reconnect", "apx"))
        for listener in tuple(self._listeners):
            # The finished slot removes a listener only after Qt emits the
            # actual finished signal; retain it until that callback arrives.
            active.append((str(listener.device_type), "listener", str(id(listener))))
        if active or self._windows_device_notifications is not None:
            now = time.monotonic()
            if now - self._shutdown_last_report_at >= 5.0:
                elapsed = now - self._shutdown_started_at
                print(
                    f"[DEVICE MONITOR] event=SHUTDOWN_PENDING active_jobs={len(active)} "
                    f"active={active!r} elapsed_seconds={elapsed:.1f} "
                    f"detail={self._shutdown_error or 'worker or PnP release pending'}", flush=True,
                )
                self._shutdown_last_report_at = now
            return
        self._listeners.clear()
        self._pending_audio_listener = False
        self._pending_psu_listener_handle = None
        self._pending_dmm_listener_handle = None
        self._shutdown_pending = False
        self._shutdown_error = ""
        self._shutdown_poll_timer.stop()
        print(
            f"[DEVICE MONITOR] event=SHUTDOWN_COMPLETED generation={self._lifecycle_generation}",
            flush=True,
        )
        self.shutdown_completed.emit(True, "")

    def refresh_from_worker(self, worker) -> None:
        """
        Rebind PSU/DMM/Oscilloscope listeners to whatever device instances
        `worker` currently holds. Call this once, only when Single Test or
        Full Test may have replaced those instances since this monitor's
        listeners were started (see HALApplication._visited_test_mode).

        Mirrors the existing _try_reconnect_psu/_try_reconnect_dmm/
        _try_reconnect_oscilloscope pattern: stop the current listener for
        that device type via _remove_dead_listener() before starting the
        replacement, so this can never produce a duplicate listener. A
        device the worker has no instance for is left untouched — this
        only rebinds already-live instances, it never discovers or opens
        anything new.
        """
        if worker is None:
            return

        self._worker = worker  # in case Single/Full Test replaced the worker object itself
        self.publish_worker_sessions(worker)

        psu_inst = getattr(worker, "psu_inst", None)
        if psu_inst is not None:
            self._ensure_psu_listener(psu_inst)
            self._disconnected_devices.discard("PSU (Power Supply)")
            worker.device_status["PSU (Power Supply)"] = True

        dmm_conn = getattr(worker, "dmm_connection", None)
        if dmm_conn is not None:
            self._ensure_dmm_listener(dmm_conn)
            self._disconnected_devices.discard("DMM (Digital Multimeter)")
            worker.device_status["DMM (Digital Multimeter)"] = True

        osc_conn = getattr(worker, "oscilloscope_connection", None)
        if osc_conn is not None:
            self._remove_dead_listener(DeviceType.OSC)
            self._start(OscilloscopeListener(osc_conn))
            self._disconnected_devices.discard("Oscilloscope")
            worker.device_status["Oscilloscope"] = True
        self.publish_worker_sessions(worker)

        # Microcontroller (ISTJ) — this method previously left MCU
        # completely untouched, unlike PSU/DMM/Oscilloscope above. That
        # meant arriving here via the "came from Single/Full Test" path
        # could leave NO STM32Listener running at all: whatever the card
        # showed was just leftover status, with nothing actually polling
        # OUTP? CH3. Manually turning CH3 off was then invisible — there
        # was no thread watching it. Mirror the same
        # existing-listener-first pattern refresh_for_self_test() already
        # uses, so this path also guarantees a live listener (or an
        # honest "Not Connected") instead of a silently unmonitored card.
        psu_inst = getattr(worker, "psu_inst", None)
        if psu_inst is not None:
            existing_mcu = next(
                (lst for lst in self._listeners
                 if lst.device_type == DeviceType.MCU and lst.isRunning()),
                None,
            )
            if existing_mcu is None:
                self._restart_mcu_listener(worker)

    def refresh_dmm_after_test_return(self, worker, _race_retries=2) -> bool:
        """Validate and synchronize the authoritative DMM session on return.

        This method runs on the background refresh thread. A responsive
        registry session wins over compatibility references; when no active
        registry session exists, the existing reader/worker handles may be
        reused only after an IDN validation. Failed active sessions are
        retired safely and recovered through the monitor's saved-address
        reconnect path.
        """
        if worker is None:
            return False
        self._worker = worker
        from core import dmm_reader

        ui_name = "DMM (Digital Multimeter)"
        try:
            current = self.registry.get("dmm")
            starting_generation = current.generation
            candidates = []
            if current.connected and current.handle is not None:
                candidates.append(current.handle)
            else:
                reader_handle = dmm_reader._dmm
                worker_handle = getattr(worker, "dmm_connection", None)
                for handle in (reader_handle, worker_handle):
                    if handle is not None and all(handle is not item for item in candidates):
                        candidates.append(handle)

            for candidate in candidates:
                try:
                    with self._dmm_io_lock():
                        identity = candidate.query("*IDN?").strip()
                    cfg = self.DEVICE_IDENTIFIERS["DMM"]["idn_keywords"]
                    if not all(keyword in identity.upper() for keyword in cfg):
                        raise RuntimeError(f"Unexpected DMM identity: {identity!r}")
                except Exception as exc:
                    print(f"[DMM RETURN REFRESH] Candidate validation failed: {exc}")
                    continue

                current = self.registry.get("dmm")
                if current.generation != starting_generation:
                    if current.connected and _race_retries > 0:
                        return self.refresh_dmm_after_test_return(
                            worker, _race_retries - 1,
                        )
                    continue
                if current.handle is candidate and current.connected:
                    session = current
                else:
                    managers = getattr(worker, "resource_managers", {})
                    manager = current.resource_manager or managers.get("shared_scan")
                    owner = current.resource_manager_owner or (
                        "Test return DMM validation" if manager is not None else None
                    )
                    # Stop the previous listener before replacing its session.
                    self._remove_dead_listener(DeviceType.DMM)
                    with self._dmm_io_lock():
                        latest = self.registry.get("dmm")
                        if latest.generation != current.generation:
                            continue
                        session = self.registry.publish(
                            "dmm", candidate,
                            resource_name=getattr(candidate, "resource_name", None),
                            identity=identity,
                            resource_manager=manager,
                            resource_manager_owner=owner,
                            io_lock=self._dmm_io_lock(),
                            expected_generation=starting_generation,
                        )
                        if session is None:
                            continue
                        dmm_reader._dmm = candidate

                with self._dmm_io_lock():
                    # Do not synchronize to a candidate that lost a publish race.
                    latest = self.registry.get("dmm")
                    if not latest.connected or latest.handle is not candidate:
                        continue
                    dmm_reader._dmm = candidate
                    worker.dmm_connection = candidate
                    worker.device_status[ui_name] = True
                self._ensure_dmm_listener(candidate)
                self._disconnected_devices.discard(ui_name)
                return True

            # No existing reference validated. Retire only the still-current
            # authoritative session, then use the existing targeted recovery.
            current = self.registry.get("dmm")
            if (current.generation != starting_generation and current.connected
                    and _race_retries > 0):
                return self.refresh_dmm_after_test_return(
                    worker, _race_retries - 1,
                )
            if current.connected and current.handle is not None:
                listener_stopped = self._remove_dead_listener(DeviceType.DMM)
                with self._dmm_io_lock():
                    latest = self.registry.get("dmm")
                    if (latest.generation == starting_generation
                            and latest.generation == current.generation
                            and latest.handle is current.handle):
                        retired = self.registry.mark_disconnected(
                            "dmm", "DMM validation failed after test return",
                            expected_generation=current.generation,
                            clear_handle=True,
                        )
                        if retired is not None:
                            if listener_stopped:
                                try:
                                    current.handle.close()
                                except Exception:
                                    pass
                            dmm_reader._dmm = None
                            worker.dmm_connection = None
                            worker.device_status[ui_name] = False
                            self._disconnected_devices.add(ui_name)

            if self._try_reconnect_dmm():
                session = self.registry.get("dmm")
                if session.connected and session.handle is not None:
                    with self._dmm_io_lock():
                        dmm_reader._dmm = session.handle
                        worker.dmm_connection = session.handle
                        worker.device_status[ui_name] = True
                    self._disconnected_devices.discard(ui_name)
                    return True
        except Exception as exc:
            print(f"[DMM RETURN REFRESH] Validation/recovery failed: {exc}")

        latest = self.registry.get("dmm")
        if latest.connected and latest.handle is not None:
            if _race_retries > 0:
                return self.refresh_dmm_after_test_return(
                    worker, _race_retries - 1,
                )
            worker.dmm_connection = None
            worker.device_status[ui_name] = False
            return False
        worker.dmm_connection = None
        worker.device_status[ui_name] = False
        with self._dmm_io_lock():
            if not self.registry.get("dmm").connected:
                dmm_reader._dmm = None
        self._disconnected_devices.add(ui_name)
        return False

    def _rediscover_registered_psu(self, worker, stale_handle=None):
        """Replace a failed PSU session through its registered owner/manager."""
        current = self.registry.get("psu")
        manager = (current.resource_manager
                   or getattr(worker, "resource_managers", {}).get("psu"))
        known_resource = (
            current.resource_name
            or getattr(stale_handle, "resource_name", None)
            or getattr(worker, "psu_connection", None)
        )
        consumers_quiet = True
        for device_type in (DeviceType.PSU, DeviceType.MCU):
            consumers_quiet = self._remove_dead_listener(device_type) and consumers_quiet
        if manager is None:
            print("[PSU REFRESH] Registered PSU ResourceManager unavailable; rediscovery refused")
            return None
        if not consumers_quiet:
            print("[PSU REFRESH] PSU rediscovery refused while an old listener is still active")
            return None

        old = stale_handle
        with self._psu_lock:
            publish = getattr(worker, "publish_psu_session", None)
            if callable(publish):
                publish(None, "Device Monitor self-test refresh replacing PSU")
            else:
                worker.psu_inst = None
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass

            try:
                from psu.psu_helpers import find_psu, find_psu_specific
                replacement = (find_psu_specific(known_resource, rm=manager)
                               if known_resource else find_psu(rm=manager))
            except Exception as exc:
                print(f"[PSU REFRESH] Targeted PSU rediscovery failed: {exc}")
                replacement = None
            if replacement is None:
                return None
            if callable(publish):
                publish(replacement, "Device Monitor self-test refresh")
            else:
                worker.psu_inst = replacement
                self.publish_psu_session(
                    replacement, manager, "Device Monitor self-test refresh",
                )
            return replacement

    @_guard_oscilloscope_session(blocking=True)
    def refresh_for_self_test(self, worker) -> None:
        """
        ALWAYS called on Equipment Self Test entry (never gated by
        _visited_test_mode). Performs a genuine validate-or-discover pass
        for PSU/DMM/Oscilloscope, and a liveness check (no reconnect) for
        the global APx, then rebinds every listener to the resulting
        instances. Leaves worker.device_status fully truthful before
        EquipmentSelfCheckScreen is constructed.
        """
        if worker is None:
            return
        self._worker = worker

        for lst in self._listeners:
            try:
                if not lst.pause(timeout=10.0):
                    print(f"[PSU REFRESH] {lst.device_type} listener did not quiesce")
            except Exception as exc:
                print(f"[PSU REFRESH] Could not pause {lst.device_type} listener: {exc}")

        psu_resource = None
        dmm_resource = None

        # ---------------- PSU ----------------
        psu_ok = False
        published = self.registry.get("psu")
        inst = published.handle if published.connected else getattr(worker, "psu_inst", None)
        if inst is not None:
            try:
                with self._psu_lock:
                    resp = inst.query("*IDN?")
                psu_ok = bool(resp)
            except Exception:
                psu_ok = False
        if not psu_ok:
            inst = self._rediscover_registered_psu(worker, inst)
            psu_ok = inst is not None
        if psu_ok:
            worker.psu_inst = inst
            psu_resource = getattr(inst, "resource_name", None)
            self._ensure_psu_listener(inst)
            self._disconnected_devices.discard("PSU (Power Supply)")
        else:
            worker.psu_inst = None
            self._remove_dead_listener(DeviceType.PSU)
            self._disconnected_devices.add("PSU (Power Supply)")
        worker.device_status["PSU (Power Supply)"] = psu_ok

        # ---------------- DMM ----------------
        from core import dmm_reader
        dmm_ok = False
        published = self.registry.get("dmm")
        dmm_identity = None
        inst = published.handle if published.connected else getattr(worker, "dmm_connection", None)
        if inst is not None:
            try:
                with self._dmm_io_lock():
                    inst.write("*CLS")
                    resp = inst.query("*IDN?")
                dmm_ok = bool(resp)
                dmm_identity = resp.strip() if resp else None
            except Exception as exc:
                print(f"[DMM REFRESH] *CLS / *IDN? validation failed: {exc}")
                is_authoritative = published.connected and published.handle is inst
                try:
                    from core.dmm_reader import _is_transport_error
                    is_transport_failure = _is_transport_error(exc)
                except Exception:
                    is_transport_failure = True
                if is_authoritative and not is_transport_failure:
                    # A rejected status-clear command does not invalidate an
                    # otherwise authoritative session. Confirm it still
                    # answers IDN, report the CLS failure, and retain it.
                    try:
                        with self._dmm_io_lock():
                            resp = inst.query("*IDN?")
                        dmm_ok = bool(resp)
                        dmm_identity = resp.strip() if resp else None
                    except Exception:
                        dmm_ok = False
                elif is_authoritative and is_transport_failure:
                    # This is a genuine transport failure; let the existing
                    # disconnect/recovery path retire the broken handle.
                    self._on_disconnected(
                        DeviceType.DMM,
                        f"DMM transport failed during *CLS validation: {exc}",
                    )
                    published = self.registry.get("dmm")
                    dmm_ok = False
                else:
                    dmm_ok = False
        if not dmm_ok:
            from core.dmm_discovery import discover_dmm  
            exclude = {psu_resource} if psu_resource else set()
            dmm_ok, _msg, inst = discover_dmm(
                exclude_resources=exclude, log_fn=print, clear_status=True,
            )
        if dmm_ok:
            with self._dmm_io_lock():
                current = self.registry.publish(
                    "dmm", inst,
                    resource_name=getattr(inst, "resource_name", None),
                    identity=dmm_identity,
                    resource_manager=published.resource_manager,
                    resource_manager_owner=published.resource_manager_owner or "Self-test refresh",
                    io_lock=self._dmm_io_lock(),
                    expected_generation=published.generation,
                )
                if current is None:
                    current = self.registry.get("dmm")
                    inst = current.handle if current.connected else None
                    dmm_ok = inst is not None
                worker.dmm_connection = inst if dmm_ok else None
                dmm_reader._dmm = inst if dmm_ok else None
            dmm_resource = getattr(inst, "resource_name", None)
            if dmm_ok:
                self._ensure_dmm_listener(inst)
                self._disconnected_devices.discard("DMM (Digital Multimeter)")
            else:
                self._remove_dead_listener(DeviceType.DMM)
                self._disconnected_devices.add("DMM (Digital Multimeter)")
        else:
            with self._dmm_io_lock():
                disconnected = self.registry.mark_disconnected(
                    "dmm", "DMM validation failed",
                    expected_generation=published.generation, clear_handle=True,
                )
                if disconnected is None:
                    current = self.registry.get("dmm")
                    dmm_ok = current.connected and current.handle is not None
                    inst = current.handle if dmm_ok else None
                worker.dmm_connection = inst if dmm_ok else None
                dmm_reader._dmm = inst if dmm_ok else None
            if dmm_ok:
                self._ensure_dmm_listener(inst)
                self._disconnected_devices.discard("DMM (Digital Multimeter)")
            else:
                self._remove_dead_listener(DeviceType.DMM)
                self._disconnected_devices.add("DMM (Digital Multimeter)")
        worker.device_status["DMM (Digital Multimeter)"] = dmm_ok

        # ---------------- Oscilloscope ----------------
        osc_ok = False
        published = self.registry.get("oscilloscope")
        inst = (published.handle if published.connected
                else getattr(worker, "oscilloscope_connection", None))
        osc_conn = None
        if inst is not None:
            try:
                resp = inst.query("*IDN?")
                osc_ok = bool(resp)
            except Exception:
                osc_ok = False
        if not osc_ok:
            from devices.oscilloscope_connection import OscilloscopeConnection
            osc_conn = OscilloscopeConnection()
            claimed = set()
            if psu_resource:
                claimed.add(psu_resource)
            if dmm_resource:
                claimed.add(dmm_resource)
            osc_conn.claimed_visa_resources = claimed
            osc_ok = osc_conn.discover_and_connect()
            inst = osc_conn.instrument if osc_ok else None
        if osc_ok and osc_conn is not None:
            # The freshly discovered handle belongs to this connection's VISA
            # ResourceManager. Publishing only the handle here used to let
            # publish_worker_sessions attach worker.resource_managers['shared_scan']
            # instead. A Resource opened by one manager must never be handed to
            # self-test with another manager's session identity.
            identity = None
            if osc_conn.identification is not None:
                identification = osc_conn.identification
                identity = ",".join((
                    identification.manufacturer, identification.model,
                    identification.serial_number, identification.firmware_version,
                ))
            session = self.registry.publish(
                "oscilloscope", inst,
                resource_name=osc_conn.resource_string or getattr(inst, "resource_name", None),
                identity=identity,
                resource_manager=osc_conn.rm,
                resource_manager_owner="DeviceMonitor.refresh_for_self_test",
                expected_generation=published.generation,
            )
            if session is None:
                # A concurrent targeted reconnect won publication. Keep that
                # authoritative session; never replace it with this scan's
                # possibly older candidate.
                latest = self.registry.get("oscilloscope")
                if latest.connected and latest.handle is not None:
                    if latest.handle is not inst:
                        try:
                            osc_conn.close_instrument_only()
                        except Exception:
                            pass
                    inst = latest.handle
                    osc_ok = True
                else:
                    try:
                        osc_conn.close_instrument_only()
                    except Exception:
                        pass
                    inst = None
                    osc_ok = False
        if osc_ok:
            worker.oscilloscope_connection = inst
            self._remove_dead_listener(DeviceType.OSC)
            self._start(OscilloscopeListener(inst))
            self._disconnected_devices.discard("Oscilloscope")
        else:
            worker.oscilloscope_connection = None
            self._remove_dead_listener(DeviceType.OSC)
            self._disconnected_devices.add("Oscilloscope")
        worker.device_status["Oscilloscope"] = osc_ok

        # ---------------- Microcontroller (ISTJ) ----------------
        # CH3 is the MCU's only power source, and its listener may have
        # been explicitly stopped without ever getting to notice CH3's
        # real state (e.g. PSU shutdown on the last time this screen was
        # left). Re-derive status from CH3 itself rather than trusting
        # whatever device_status was carried over.
        mcu_ok = False
        if psu_ok:
            try:
                with self._psu_lock:
                    ch3_state = worker.psu_inst.query("OUTP? CH3").strip().upper()
                if ch3_state in ("1", "ON"):
                    # If a live STM32Listener already exists and is running,
                    # trust it instead of tearing it down and reopening the
                    # COM port. _restart_mcu_listener() closes then reopens
                    # the serial handle — on some OSes the port isn't
                    # immediately reusable right after close(), so an
                    # already-healthy connection can transiently fail that
                    # reopen and flip Connected -> Disconnected a moment
                    # after this screen showed it as Connected.
                    existing_mcu = next(
                        (lst for lst in self._listeners
                         if lst.device_type == DeviceType.MCU and lst.isRunning()),
                        None,
                    )
                    if existing_mcu is not None:
                        mcu_ok = True
                        worker.device_status["Microcontroller"] = True
                    else:
                        mcu_ok = self._restart_mcu_listener(worker)  # sets status True + emits on success
            except Exception:
                mcu_ok = False
        if not mcu_ok:
            self._set_mcu_status(worker, False, "CH3 not ON or ISTJ COM port unavailable")

        # ---------------- Audio Analyzer (liveness only, no reconnect) ----
        from devices.apx_analyzer import apx_session_health
        state, _version, _apx = apx_session_health()
        apx_ok = state == "healthy"
        self._remove_dead_listener(DeviceType.AUDIO)
        if apx_ok:
            self._start(AudioAnalyzerListener())
            self._disconnected_devices.discard("Audio Analyzer")
        else:
            self._disconnected_devices.add("Audio Analyzer")
        worker.device_status["Audio Analyzer"] = apx_ok

        for lst in self._listeners:
            try:
                lst.resume()
            except Exception:
                pass
        self.publish_worker_sessions(worker)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _start(self, listener):
        if self._shutdown_in_progress or self._shutdown_pending:
            print(f"[DEVICE MONITOR] listener start rejected during shutdown: {listener.device_type}", flush=True)
            listener.stop()
            return False
        with self._listeners_lock:
            if any(lst.device_type == listener.device_type and lst.isRunning()
                   and getattr(lst, "_running", False) for lst in self._listeners):
                listener.stop()
                return False
            listener.finished.connect(self._on_listener_thread_finished)
            listener.disconnected.connect(self._on_disconnected)
            if listener.device_type == DeviceType.PSU:
                listener.registry_generation = self.registry.get("psu").generation
            self._listeners.append(listener)
            track_worker(listener, label=f"DeviceListener:{listener.device_type}",
                         registry=self.registry, owner=self._worker)
            listener.start()
            return True

    def _remove_reconnect_job(self, name, thread):
        if self._reconnect_jobs.get(name) is thread:
            self._reconnect_jobs.pop(name, None)
        print(
            f"[DEVICE MONITOR] device={name} job={thread.job_id} "
            f"event=WORKER_FINISHED state={thread.state} "
            f"lifecycle_generation={thread.lifecycle_generation} "
            f"device_generation={thread.device_generation} error={thread.error or ''}",
            flush=True,
        )
        crash_event("DEVICE_RECOVERY_WORKER_COMPLETED", registry=self.registry,
                    owner=self._worker, device=name, result=thread.state,
                    error_type=type(thread.error).__name__ if thread.error else None,
                    device_generation=thread.device_generation)
        if self._shutdown_pending:
            self._poll_shutdown_workers()

    def _remove_removal_job(self, name, thread):
        if self._removal_jobs.get(name) is thread:
            self._removal_jobs.pop(name, None)
        print(
            f"[DEVICE MONITOR] device={name} job={thread.job_id} "
            f"event=WORKER_FINISHED state={thread.state} "
            f"lifecycle_generation={thread.lifecycle_generation} "
            f"device_generation={thread.device_generation} error={thread.error or ''}",
            flush=True,
        )
        crash_event("DEVICE_REMOVAL_WORKER_COMPLETED", registry=self.registry,
                    owner=self._worker, device=name, result=thread.state,
                    error_type=type(thread.error).__name__ if thread.error else None,
                    device_generation=thread.device_generation)
        if self._shutdown_pending:
            self._poll_shutdown_workers()

    @pyqtSlot()
    def _on_monitor_job_finished(self):
        """Handle QThread.finished in this QObject's thread and release refs."""
        thread = self.sender()
        if thread is None:
            return
        for name, job in tuple(self._reconnect_jobs.items()):
            if job is thread:
                self._remove_reconnect_job(name, thread)
                return
        for name, job in tuple(self._removal_jobs.items()):
            if job is thread:
                self._remove_removal_job(name, thread)
                return

    def _ensure_dmm_listener(self, handle):
        current = next((lst for lst in self._listeners
                        if lst.device_type == DeviceType.DMM
                        and getattr(lst, "resource", None) is handle
                        and lst.isRunning()
                        and getattr(lst, "_running", False)), None)
        if current is not None:
            return True
        if not self._remove_dead_listener(DeviceType.DMM):
            self._pending_dmm_listener_handle = handle
            return False
        self._pending_dmm_listener_handle = None
        return self._start(self._new_dmm_listener(handle))

    def _ensure_psu_listener(self, handle):
        current = next((lst for lst in self._listeners
                        if lst.device_type == DeviceType.PSU
                        and getattr(lst, "psu_inst", None) is handle
                        and lst.isRunning()
                        and getattr(lst, "_running", False)), None)
        if current is not None:
            return True
        if not self._remove_dead_listener(DeviceType.PSU):
            self._pending_psu_listener_handle = handle
            return False
        self._pending_psu_listener_handle = None
        return self._start(PSUListener(handle, self._psu_lock, psu_owner=self._worker))

    def _ensure_oscilloscope_listener(self, handle):
        current = next((lst for lst in self._listeners
                        if lst.device_type == DeviceType.OSC
                        and getattr(lst, "resource", None) is handle
                        and lst.isRunning()
                        and getattr(lst, "_running", False)), None)
        if current is not None:
            return True
        if not self._remove_dead_listener(DeviceType.OSC):
            return False
        return self._start(OscilloscopeListener(handle))

    def _ensure_audio_listener(self):
        """Restart one APx listener without waiting in the GUI callback."""
        with self._listeners_lock:
            running = [lst for lst in self._listeners
                       if lst.device_type == DeviceType.AUDIO and lst.isRunning()]
            if any(getattr(lst, "_running", False) for lst in running):
                return True
            if running:
                self._pending_audio_listener = True
                return False
            self._listeners = [lst for lst in self._listeners
                               if lst.device_type != DeviceType.AUDIO]
            self._pending_audio_listener = False
            return self._start(AudioAnalyzerListener())

    def _schedule_device_removal_cleanup(self, ui_name, dtype, registry_key, handle):
        if handle is None or self._shutdown_in_progress or self._shutdown_pending:
            return
        prior = self._removal_jobs.get(ui_name)
        if prior is not None and prior.isRunning():
            return
        cleanup = _DeviceRemovalThread(self, ui_name, dtype, registry_key, handle)
        self._removal_jobs[ui_name] = cleanup
        cleanup.finished.connect(self._on_monitor_job_finished)
        track_worker(cleanup, label=f"DeviceRemoval:{ui_name}",
                     registry=self.registry, owner=self._worker)
        cleanup.start()

    @pyqtSlot()
    def _on_listener_thread_finished(self):
        """Start deferred instrument listeners after their predecessors exit."""
        if self._shutdown_pending or self._shutdown_in_progress:
            self._listeners = [lst for lst in self._listeners if lst.isRunning()]
            self._poll_shutdown_workers()
            return
        with self._listeners_lock:
            audio_running = any(
                lst.device_type == DeviceType.AUDIO and lst.isRunning()
                for lst in self._listeners
            )
            if self._pending_audio_listener and not audio_running:
                self._listeners = [lst for lst in self._listeners
                                   if lst.device_type != DeviceType.AUDIO]
                self._pending_audio_listener = False
                self._start(AudioAnalyzerListener())
            elif not audio_running:
                self._listeners = [lst for lst in self._listeners
                                   if lst.device_type != DeviceType.AUDIO]
        pending_psu = self._pending_psu_listener_handle
        if pending_psu is not None and not self._self_test_status_suppressed:
            if not any(lst.device_type == DeviceType.PSU and lst.isRunning()
                       for lst in self._listeners):
                session = self.registry.get("psu")
                if session.connected and session.handle is pending_psu:
                    if self._remove_dead_listener(DeviceType.PSU):
                        self._pending_psu_listener_handle = None
                        self._start(PSUListener(
                            pending_psu, self._psu_lock, psu_owner=self._worker,
                        ))
                else:
                    self._pending_psu_listener_handle = None
        pending = self._pending_dmm_listener_handle
        if pending is None or self._self_test_status_suppressed:
            return
        if any(lst.device_type == DeviceType.DMM and lst.isRunning()
               for lst in self._listeners):
            return
        session = self.registry.get("dmm")
        if not session.connected or session.handle is not pending:
            self._pending_dmm_listener_handle = None
            return
        self._remove_dead_listener(DeviceType.DMM)
        self._pending_dmm_listener_handle = None
        self._start(self._new_dmm_listener(pending))

    def _remove_dead_listener(self, device_type: DeviceType):
        """
        Stop and remove any listener whose device_type matches.
        Called before spawning a replacement so we never run duplicates.
        A listener that fails to stop within the wait is kept in the
        survivors list (never dropped) so its QThread reference stays
        alive until it genuinely finishes — this does mean a caller
        could theoretically end up with two listeners of the same type
        briefly; that's preferable to a fatal Qt abort from destroying
        a running QThread.
        """
        with self._listeners_lock:
            survivors = []
            all_stopped = True
            for lst in self._listeners:
                if lst.device_type == device_type:
                    lst.stop()
                    lst.wait(1000)
                    if lst.isRunning():
                        print(f"[LISTENER] {device_type} did not stop within 1s during replace — keeping reference")
                        survivors.append(lst)
                        all_stopped = False
                        continue
                    # Stop only the private MCU listener handle; the shared
                    # controller serial connection remains open.
                    if device_type == DeviceType.MCU:
                        try:
                            ser = getattr(lst, "ser", None)
                            if (ser is not None and ser.is_open
                                    and ser is not STM32RelayController._default_state_conn):
                                ser.close()
                        except Exception:
                            pass
                else:
                    survivors.append(lst)
            self._listeners = survivors
            return all_stopped

    # ------------------------------------------------------------------
    # Disconnect handling
    # ------------------------------------------------------------------

    def _on_disconnected(self, device_type: DeviceType, message: str):
        # A listener can emit its final disconnect while stop_all() is
        # quiescing it. Shutdown owns that transition; do not mutate the
        # registry or enqueue a fresh reconnect/removal job from the signal.
        if self._shutdown_in_progress or self._shutdown_pending:
            return
        ui_name = self.DEVICE_UI_NAMES.get(device_type, str(device_type))
        registry_key = {
            DeviceType.PSU: "psu", DeviceType.DMM: "dmm",
            DeviceType.OSC: "oscilloscope", DeviceType.AUDIO: "audio_analyzer",
            DeviceType.MCU: "istj",
        }.get(device_type)
        if device_type == DeviceType.PSU:
            # PSU failures are queued across the Qt thread boundary. Reject a
            # failure captured from an older handle/generation before it can
            # invalidate the current registry session.
            listener = self.sender()
            with self._psu_lock:
                current = self.registry.get("psu")
                if ui_name in self._disconnected_devices and not current.connected:
                    return
                failed_handle = getattr(listener, "disconnect_handle", None)
                failed_generation = getattr(listener, "disconnect_generation", None)
                if listener is not None and failed_handle is not None:
                    if failed_handle is not current.handle:
                        return
                    if (failed_generation is not None
                            and failed_generation != current.generation):
                        return
                retired = self.mark_psu_session_disconnected(
                    message, expected_generation=current.generation,
                    source="PSUListener",
                )
                if retired is None:
                    return
            return
        if device_type == DeviceType.DMM:
            # Ignore a delayed disconnect signal from a listener that used a
            # superseded handle; it must not mark a newer session down.
            listener = self.sender()
            with self._dmm_io_lock():
                current = self.registry.get("dmm")
                if ui_name in self._disconnected_devices and not current.connected:
                    return
                if (listener is not None
                        and getattr(listener, "resource", None) is not current.handle):
                    return
                retired_handle = current.handle
                self.registry.mark_disconnected(
                    "dmm", message, expected_generation=current.generation,
                    clear_handle=True,
                )
                self._schedule_device_removal_cleanup(
                    ui_name, DeviceType.DMM, "dmm", retired_handle,
                )
        elif device_type == DeviceType.MCU:
            listener = self.sender()
            current = self.registry.get("istj")
            if ui_name in self._disconnected_devices and not current.connected:
                return
            if (listener is not None
                    and getattr(listener, "ser", None) is not current.handle):
                return
            self.close_istj_session(message)
        elif registry_key:
            current = self.registry.get(registry_key)
            if ui_name in self._disconnected_devices and not current.connected:
                return
            if device_type == DeviceType.OSC:
                # Ignore a late failure emitted by a listener attached to a
                # session that has already been superseded. This mirrors the
                # DMM guard and prevents stale listeners invalidating the new
                # authoritative scope session.
                listener = self.sender()
                if (listener is not None
                        and getattr(listener, "resource", None) is not current.handle):
                    return
            self.registry.mark_disconnected(registry_key, message)
            if device_type in (DeviceType.PSU, DeviceType.OSC):
                self._schedule_device_removal_cleanup(
                    ui_name, device_type, registry_key, current.handle,
                )
        if self._worker is not None:
            self._worker.device_status[ui_name] = False
            if device_type == DeviceType.DMM:
                self._worker.dmm_connection = None
        if device_type == DeviceType.DMM:
            try:
                from core import dmm_reader
                with dmm_reader._dmm_lock:
                    dmm_reader._dmm = None
            except Exception as exc:
                print(f"[DMM SESSION] compatibility reference clear failed: {exc}", flush=True)

        if device_type == DeviceType.MCU and self._suppress_mcu_ui_signals:
            self._disconnected_devices.add(ui_name)
            self._mcu_ui_signal_pending = ("disconnected", message)
            return

        if self._self_test_status_suppressed:
            self._disconnected_devices.add(ui_name)
        elif ui_name not in self._disconnected_devices:
            self._disconnected_devices.add(ui_name)
            self._recovery_reasons[ui_name] = "SESSION_UNHEALTHY"
            self._retry_due[ui_name] = time.monotonic()
            self._reconnect_generations[ui_name] = self._reconnect_generations.get(ui_name, 0) + 1
            self._last_transition_at[ui_name] = time.perf_counter()
            diagnostic_name = {
                "PSU (Power Supply)": "PSU", "DMM (Digital Multimeter)": "DMM",
                "Oscilloscope": "Oscilloscope", "Microcontroller": "ISTJ",
                "Audio Analyzer": "APx",
            }.get(ui_name, ui_name)
            print(
                f"[DEVICE STATE] device={diagnostic_name} state=DISCONNECTED "
                f"source=VISA_OR_LISTENER error={message}", flush=True,
            )
            print(
                f"[DEVICE RECOVERY] device={diagnostic_name} event=RECOVERY_QUEUED "
                "source=VISA_OR_LISTENER", flush=True,
            )
            print(f"[DEVICE LATENCY] device={ui_name} event=VISA_OR_LISTENER_FAILURE status_emitted_ms=0.0", flush=True)
            self.device_disconnected.emit(ui_name, message)

    # ------------------------------------------------------------------
    # Reconnect polling (timer only schedules background recovery)
    # ------------------------------------------------------------------

    def _poll_reconnect(self):
        if self._shutdown_in_progress or self._shutdown_pending or not self._monitoring_active:
            return
        if self._self_test_status_suppressed:
            return
        now = time.monotonic()
        if not self._disconnected_devices:
            if now - self._no_recovery_log_at >= 60.0:
                print("[TARGETED SCAN] no disconnected devices; no hardware discovery required", flush=True)
                self._no_recovery_log_at = now
            return
        # A self-test pre-step may have requested the timer stop via a
        # QueuedConnection invokeMethod, which is asynchronous and does
        # not guarantee this callback won't still fire once more before
        # the stop is processed. _suppress_mcu_ui_signals is a plain
        # attribute, set synchronously by the self-test worker BEFORE it
        # requests the timer stop, so checking it here closes that race
        # window for the device the suppression cares about.
        if self._suppress_mcu_ui_signals and "Microcontroller" in self._disconnected_devices:
            return   # a self test owns PSU/DMM/scope/APx/COM: reconnect nothing now

        for ui_name in list(self._disconnected_devices):
            if (ui_name == "Microcontroller"
                    and "PSU (Power Supply)" in self._disconnected_devices):
                # ISTJ is powered from CH3; retry COM only after PSU/CH3 recovery.
                continue
            if ui_name in self._reconnect_jobs:
                continue
            removal = self._removal_jobs.get(ui_name)
            if removal is not None and removal.isRunning():
                continue
            if now < self._retry_due.get(ui_name, 0.0):
                continue
            generation = self._reconnect_generations.get(ui_name, 0)
            registry_key = self._registry_key_for_ui(ui_name)
            thread = _DeviceReconnectThread(
                self, ui_name, generation,
                lifecycle_generation=self._lifecycle_generation,
                registry_generation=self.registry.get(registry_key).generation,
            )
            self._reconnect_jobs[ui_name] = thread
            track_worker(thread, label=f"DeviceReconnect:{ui_name}",
                         registry=self.registry, owner=self._worker)
            thread.result.connect(self._on_reconnect_attempt_result, Qt.QueuedConnection)
            thread.finished.connect(self._on_monitor_job_finished)
            self._last_transition_at.setdefault(ui_name, time.perf_counter())
            attempt = self._retry_attempts.get(ui_name, 0) + 1
            reason = self._recovery_reasons.get(ui_name, "SESSION_UNHEALTHY")
            print(
                f"[TARGETED SCAN] device={ui_name} reason={reason} attempt={attempt}",
                flush=True,
            )
            print(f"[DEVICE LATENCY] device={ui_name} recovery_worker_started_ms="
                  f"{(time.perf_counter()-self._last_transition_at[ui_name])*1000:.1f}", flush=True)
            thread.start()

    @pyqtSlot(str, int, bool)
    def _on_reconnect_attempt_result(self, ui_name, generation, recovered):
        if self._shutdown_in_progress or self._self_test_status_suppressed:
            return
        if generation != self._reconnect_generations.get(ui_name, 0):
            print(f"[DEVICE LATENCY] device={ui_name} stale recovery result ignored", flush=True)
            return
        if (ui_name == "Microcontroller"
                and "PSU (Power Supply)" in self._disconnected_devices):
            self._retry_due[ui_name] = time.monotonic() + 1.0
            print(
                "[DEVICE RECONNECT] ISTJ recovery result deferred until PSU/CH3 recovery",
                flush=True,
            )
            return
        if not recovered:
            attempt = self._retry_attempts.get(ui_name, 0) + 1
            self._retry_attempts[ui_name] = attempt
            if ui_name == "Audio Analyzer":
                delay = self._apx_retry_backoff_seconds[
                    min(attempt - 1, len(self._apx_retry_backoff_seconds) - 1)
                ]
                job = self._reconnect_jobs.get(ui_name)
                reason = getattr(job, "error", None) if job is not None else None
                if reason and "incompatible" in reason.lower():
                    delay = max(delay, self._apx_retry_backoff_seconds[-1])
                    print(
                        "[APX RECOVERY] Existing APx application/version conflict; "
                        "leaving the process untouched and waiting before another attempt: "
                        f"{reason}", flush=True,
                    )
            else:
                delay = self._retry_backoff_seconds[min(attempt - 1, len(self._retry_backoff_seconds) - 1)]
            self._retry_due[ui_name] = time.monotonic() + delay
            print(
                f"[TARGETED SCAN] device={ui_name} result=NOT_READY retry_in={delay:.0f}s "
                f"attempt={attempt}", flush=True,
            )
            return
        registry_key = {
            "PSU (Power Supply)": "psu", "Oscilloscope": "oscilloscope",
            "DMM (Digital Multimeter)": "dmm", "Audio Analyzer": "audio_analyzer",
            "Microcontroller": "istj",
        }[ui_name]
        session = self.registry.get(registry_key)
        if not session.connected or session.handle is None:
            attempt = self._retry_attempts.get(ui_name, 0) + 1
            self._retry_attempts[ui_name] = attempt
            delay = self._retry_backoff_seconds[min(attempt - 1, len(self._retry_backoff_seconds) - 1)]
            self._retry_due[ui_name] = time.monotonic() + delay
            return
        print(
            f"[TARGETED SCAN] device={ui_name} result=VALIDATED resource={session.resource_name}",
            flush=True,
        )
        print(
            f"[TARGETED SCAN] device={ui_name} result=PUBLISHED generation={session.generation}",
            flush=True,
        )
        self._retry_attempts[ui_name] = 0
        self._retry_due[ui_name] = 0.0
        if ui_name == "Microcontroller":
            self._set_mcu_status(self._worker, True, "reconnect poll recovered")
            return
        if ui_name == "Audio Analyzer" and not self._ensure_audio_listener():
            # Keep the validated owner/registry session. The old listener may
            # still be unwinding; its finished callback will start one fresh
            # listener before the next validation poll emits this transition.
            self._pending_audio_listener = True
            self._retry_due[ui_name] = time.monotonic() + 1.0
            return
        if ui_name in self._disconnected_devices:
            self._complete_reconnect_after_listener_handoff(ui_name)

    def _complete_reconnect_after_listener_handoff(self, ui_name):
        """Emit one UI transition only after the device listener is installed."""
        registry_key = {
            "PSU (Power Supply)": "psu", "Oscilloscope": "oscilloscope",
            "DMM (Digital Multimeter)": "dmm", "Audio Analyzer": "audio_analyzer",
            "Microcontroller": "istj",
        }.get(ui_name)
        if registry_key is None:
            return False
        session = self.registry.get(registry_key)
        if not session.connected or session.handle is None:
            return False
        if ui_name == "Microcontroller" and not getattr(session.handle, "is_open", False):
            return False
        if ui_name not in self._disconnected_devices:
            return False
        dtype = {
            "PSU (Power Supply)": DeviceType.PSU,
            "Oscilloscope": DeviceType.OSC,
            "DMM (Digital Multimeter)": DeviceType.DMM,
            "Audio Analyzer": DeviceType.AUDIO,
            "Microcontroller": DeviceType.MCU,
        }[ui_name]
        listener_ready = any(
            listener.device_type == dtype
            and listener.isRunning()
            and getattr(listener, "_running", False)
            and (
                ui_name == "Audio Analyzer"
                or getattr(listener, {
                    "PSU (Power Supply)": "psu_inst", "Oscilloscope": "resource",
                    "DMM (Digital Multimeter)": "resource", "Microcontroller": "ser",
                }.get(ui_name, ""), None) is session.handle
            )
            for listener in tuple(self._listeners)
        )
        if not listener_ready:
            print(f"[DEVICE RECONNECT] device={ui_name} event=LISTENER_HANDOFF_PENDING", flush=True)
            return False
        self._disconnected_devices.discard(ui_name)
        self._retry_attempts[ui_name] = 0
        self._retry_due[ui_name] = 0.0
        if self._worker is not None:
            self._worker.device_status[ui_name] = True
        self._pending_reconnect_signal.discard(ui_name)
        self._log_device_latency(ui_name, "reconnected_signal_emitted")
        print(
            f"[DEVICE RECONNECT] device={ui_name} event=RECONNECTED_SIGNAL_EMITTED "
            f"generation={session.generation}", flush=True,
        )
        self.device_reconnected.emit(ui_name)
        if ui_name == "PSU (Power Supply)":
            self._psu_reconnect_toast_emitted = True
            self._psu_reconnect_cycle_active = False
            # Let the PSU toast enter the UI before starting the ISTJ toast.
            QTimer.singleShot(0, self._flush_mcu_reconnect_after_psu)
        return True

    def _flush_mcu_reconnect_after_psu(self):
        if (not self._mcu_reconnect_waiting_for_psu
                or not self._psu_reconnect_toast_emitted):
            return
        self._mcu_reconnect_waiting_for_psu = False
        self.device_reconnected.emit("Microcontroller")

    @pyqtSlot()
    def _on_reconnect_attempt_finished(self, ui_name, thread):
        self._remove_reconnect_job(ui_name, thread)

    # ------------------------------------------------------------------
    # Per-device reconnect strategies
    # ------------------------------------------------------------------

    @staticmethod
    def _targeted_visa_discovery(rm, config, known=None):
        """Ask VISA only for the model VID/PID being recovered."""
        vid = config["vid_keywords"][0]
        pid = config["pid_keywords"][0]
        query = f"USB?*::{vid}::{pid}::*::INSTR"
        try:
            resources = rm.list_resources(query)
        except Exception as exc:
            print(f"[DEVICE RECOVERY] Targeted VISA enumeration failed: {exc}", flush=True)
            return []
        matches = []
        for resource in resources:
            if resource == known or str(resource).startswith("ASRL"):
                continue
            resource_upper = str(resource).upper()
            if all(token.upper() in resource_upper for token in (vid, pid)):
                matches.append(str(resource))
        return matches

    @_serialize_visa_recovery
    def _try_reconnect_psu(self) -> bool:
        """
        Try the saved PSU address first, then enumerate candidate addresses
        filtered to the DP832 USB VID/PID before opening any candidate.
        """
        self._last_psu_recovery_failure_reason = None
        try:
            import pyvisa
            current = self.registry.get("psu")
            if (current.connected and current.handle is not None
                    and "PSU (Power Supply)" in self._disconnected_devices):
                print("[DEVICE RECONNECT] device=PSU event=RECOVERY_STARTED source=published-session", flush=True)
                if (not self._self_test_status_suppressed
                        and "Microcontroller" in self._disconnected_devices):
                    self._ensure_ch3_after_idle_psu_reconnect(current.handle)
                listener_ready = self._ensure_psu_listener(current.handle)
                if listener_ready:
                    print("[DEVICE RECONNECT] device=PSU event=LISTENER_HANDOFF_COMPLETE", flush=True)
                return listener_ready
            expected_generation = current.generation
            known = current.resource_name
            # Quiesce the retired listener before opening a candidate. A
            # failed stop defers this poll without retaining an unowned VISA
            # candidate; the existing reconnect timer will retry later.
            if not self._remove_dead_listener(DeviceType.PSU):
                return False
            rm = current.resource_manager or self._psu_recovery_rm
            if rm is None:
                rm = pyvisa.ResourceManager()
                self._psu_recovery_rm = rm
            cfg = self.DEVICE_IDENTIFIERS["PSU"]
            candidates = [known] if known else []
            if not known:
                candidates.extend(self._targeted_visa_discovery(rm, cfg))
            index = 0
            discovery_done = not bool(known)
            while index < len(candidates):
                if self._recovery_cancelled():
                    return False
                res = candidates[index]
                index += 1
                inst = None
                try:
                    print("[DEVICE RECONNECT] device=PSU event=RECOVERY_STARTED", flush=True)
                    self._log_device_latency("PSU (Power Supply)", f"candidate={res}")
                    stage_started = time.perf_counter()
                    inst = rm.open_resource(res, timeout=3000)
                    inst.timeout = 3000
                    self._log_device_latency("PSU (Power Supply)", "visa_open_completed", stage_started)
                    if self._recovery_cancelled():
                        with self._psu_lock:
                            inst.close()
                        return False
                    stage_started = time.perf_counter()
                    with self._psu_lock:
                        idn = inst.query("*IDN?").strip().upper()
                    self._log_device_latency("PSU (Power Supply)", "idn_validated", stage_started)
                    if "DP8" not in idn or "RIGOL" not in idn:
                        raise RuntimeError(f"Unexpected PSU identity at {res}: {idn}")
                    print("[DEVICE RECONNECT] device=PSU event=SESSION_VALIDATED", flush=True)
                    was_disconnected = "PSU (Power Supply)" in self._disconnected_devices
                    stage_started = time.perf_counter()
                    published = self.publish_psu_session(
                        inst, rm, current.resource_manager_owner or "DeviceMonitor",
                        identity=idn, announce=False,
                        expected_generation=expected_generation,
                    )
                    self._log_device_latency("PSU (Power Supply)", "session_published", stage_started)
                    if published is None:
                        winner = self.registry.get("psu")
                        if winner.handle is not inst:
                            with self._psu_lock:
                                inst.close()
                        if winner.connected and winner.handle is not None:
                            if (not self._self_test_status_suppressed
                                    and "Microcontroller" in self._disconnected_devices):
                                self._ensure_ch3_after_idle_psu_reconnect(winner.handle)
                            self._ensure_psu_listener(winner.handle)
                            return True
                        return False
                    self._psu_recovery_rm = None
                    self._retired_active_self_test_psu_handles.clear()
                    if was_disconnected:
                        # publish_psu_session maintains legacy callers by
                        # clearing this set; keep the recovery transition
                        # pending until its listener handoff is complete.
                        self._disconnected_devices.add("PSU (Power Supply)")
                    session = self.registry.get("psu")
                    print(
                        f"[TARGETED SCAN] device=PSU (Power Supply) result=PUBLISHED "
                        f"generation={session.generation}", flush=True,
                    )
                    if self._self_test_status_suppressed:
                        # The active self-test owns PSU I/O. Publish its
                        # validated replacement now, but defer listener
                        # installation until resume_after_self_test().
                        if was_disconnected:
                            self._psu_ui_reconnected_pending = True
                            self._psu_ui_disconnected_pending = False
                        print(
                            "[DEVICE RECONNECT] device=PSU event=LISTENER_HANDOFF_DEFERRED "
                            "reason=self_test_owns_session", flush=True,
                        )
                        return True
                    if (not self._self_test_status_suppressed
                            and "Microcontroller" in self._disconnected_devices):
                        self._ensure_ch3_after_idle_psu_reconnect(inst)
                    if not self._ensure_psu_listener(inst):
                        print("[DEVICE RECONNECT] device=PSU event=LISTENER_HANDOFF_PENDING", flush=True)
                        return True
                    print("[DEVICE RECONNECT] device=PSU event=LISTENER_HANDOFF_COMPLETE", flush=True)
                    return True
                except Exception as exc:
                    self._last_psu_recovery_failure_reason = (
                        f"{type(exc).__name__}: {exc}"
                    )
                    print(f"[PSU RECONNECT] Targeted recovery failed for {res}: {exc}")
                    if inst is not None and self.registry.get("psu").handle is not inst:
                        try:
                            with self._psu_lock:
                                inst.close()
                        except Exception:
                            pass
                    if res == known and not discovery_done:
                        candidates.extend(self._targeted_visa_discovery(rm, cfg, known))
                        discovery_done = True

            if not self._last_psu_recovery_failure_reason:
                self._last_psu_recovery_failure_reason = (
                    "No matching Rigol DP832 VISA resource was available."
                )

        except Exception as exc:
            self._last_psu_recovery_failure_reason = (
                f"{type(exc).__name__}: {exc}"
            )
        return False

    def _ensure_ch3_after_idle_psu_reconnect(self, psu_handle) -> bool:
        """After an idle-screen PSU recovery, ensure the ISTJ supply is ON."""
        if (self._self_test_status_suppressed or self._abort_ch3_restore_block
                or self._shutdown_in_progress or self._shutdown_pending):
            print(
                "[PSU RECONNECT] CH3 restore skipped because self-test, abort, or shutdown owns recovery",
                flush=True,
            )
            return False
        try:
            with self._psu_lock:
                state = str(psu_handle.query(":OUTP? CH3")).strip().upper()
                if state in ("1", "ON"):
                    print("[PSU RECONNECT] CH3 already ON; leaving voltage/current unchanged", flush=True)
                elif state in ("0", "OFF"):
                    print("[PSU RECONNECT] CH3 is OFF; restoring 5 V / 1 A and enabling output", flush=True)
                    psu_handle.write("SOUR3:VOLT 5.0")
                    psu_handle.write("SOUR3:CURR 1.0")
                    psu_handle.write(":OUTP CH3,ON")
                    state = str(psu_handle.query(":OUTP? CH3")).strip().upper()
                    if state not in ("1", "ON"):
                        raise RuntimeError(f"CH3 output did not verify ON (reported {state!r})")
                else:
                    raise RuntimeError(f"Invalid CH3 output readback: {state!r}")
            self.note_ch3_output_state(state)
            print("[PSU RECONNECT] CH3 recovery verified ON", flush=True)
            return True
        except Exception as exc:
            print(
                f"[PSU RECONNECT] CH3 recovery failed: {type(exc).__name__}: {exc}",
                flush=True,
            )
            return False

    def recover_psu_for_active_self_test(self, stale_handle, error):
        """Run the shared targeted DP832 recovery while a self-test owns PSU I/O.

        The paused listener is stopped before retiring the failed handle. The
        existing _try_reconnect_psu path then validates and publishes a fresh
        session through InstrumentRegistry using the existing ResourceManager.
        Listener handoff is deferred until the self-test releases ownership.
        """
        self._last_psu_recovery_failure_reason = None
        if self._shutdown_in_progress or self._shutdown_pending:
            self._last_psu_recovery_failure_reason = "Device Monitor shutdown is in progress."
            return False
        ui_name = "PSU (Power Supply)"
        with self._device_recovery_locks["psu"]:
            if not self._remove_dead_listener(DeviceType.PSU):
                self._last_psu_recovery_failure_reason = (
                    "PSU listener could not be stopped for recovery."
                )
                print("[DEVICE RECONNECT] device=PSU event=RECOVERY_DEFERRED reason=listener_busy", flush=True)
                return False
            with self._psu_lock:
                current = self.registry.get("psu")
                if current.connected and current.handle is not stale_handle:
                    # Another serialized owner already replaced the handle.
                    replacement = current.handle
                else:
                    replacement = None
                    if stale_handle is not None and not any(
                            retired is stale_handle
                            for retired in self._retired_active_self_test_psu_handles):
                        # The registry may already have cleared the handle
                        # (for example, a PnP notification arrived before the
                        # test's first SCPI command). Retire it once even when
                        # it is no longer the current published handle.
                        self._retired_active_self_test_psu_handles.append(stale_handle)
                        try:
                            stale_handle.close()
                        except Exception as close_error:
                            print(
                                f"[DEVICE RECONNECT] device=PSU stale-session close failed: "
                                f"{type(close_error).__name__}: {close_error}", flush=True,
                            )
                    if current.handle is stale_handle or current.connected:
                        self.registry.mark_disconnected(
                            "psu", str(error), expected_generation=current.generation,
                            clear_handle=True,
                        )
                    if self._worker is not None:
                        self._worker.psu_inst = None
                        status = getattr(self._worker, "device_status", None)
                        if isinstance(status, dict):
                            status[ui_name] = False
                    for listener in tuple(self._listeners):
                        if listener.device_type in (DeviceType.PSU, DeviceType.MCU):
                            listener.psu_inst = None
                    was_disconnected = ui_name in self._disconnected_devices
                    self._disconnected_devices.add(ui_name)
                    if not was_disconnected:
                        self._psu_ui_disconnected_pending = True
            if replacement is not None:
                return True
            print(
                f"[DEVICE RECONNECT] device=PSU event=RECOVERY_STARTED "
                f"source=active_self_test error={type(error).__name__}: {error}", flush=True,
            )
            recovered = self._try_reconnect_psu()
            session = self.registry.get("psu")
            if not recovered or not session.connected or session.handle is None:
                if not self._last_psu_recovery_failure_reason:
                    self._last_psu_recovery_failure_reason = (
                        getattr(session, "last_error", None)
                        or f"{type(error).__name__}: {error}"
                    )
                print("[DEVICE RECONNECT] device=PSU event=RECOVERY_FAILED", flush=True)
                return False
            print(
                f"[DEVICE RECONNECT] device=PSU event=SESSION_PUBLISHED "
                f"generation={session.generation} resource={session.resource_name}", flush=True,
            )
            return True

    @_guard_oscilloscope_session(blocking=False)
    @_serialize_visa_recovery
    @_skip_if_osc_recovery_active
    def _try_reconnect_oscilloscope(self) -> bool:
        """
        Reconnect Oscilloscope — matched by VID/PID keywords in VISA resource
        string, confirmed by *IDN? keywords. No serial or resource hard-bind.
        """
        if self._suppress_mcu_ui_signals:
            return False
        from devices.oscilloscope_connection import OSC_IO_LOCK
        cfg = self.DEVICE_IDENTIFIERS["OSC"]
        try:
            import pyvisa
            current = self.registry.get("oscilloscope")
            if (current.connected and current.handle is not None
                    and "Oscilloscope" in self._disconnected_devices):
                print("[DEVICE RECONNECT] device=Oscilloscope event=RECOVERY_STARTED source=published-session", flush=True)
                ready = self._ensure_oscilloscope_listener(current.handle)
                if ready:
                    print("[DEVICE RECONNECT] device=Oscilloscope event=LISTENER_HANDOFF_COMPLETE", flush=True)
                return ready
            expected_generation = current.generation
            rm = current.resource_manager or getattr(self, "_osc_recovery_rm", None)
            if rm is None:
                rm = pyvisa.ResourceManager()
                self._osc_recovery_rm = rm
            known = current.resource_name
            candidates = [known] if known else []
            if not known:
                candidates = self._targeted_visa_discovery(rm, cfg)
            if not self._remove_dead_listener(DeviceType.OSC):
                return False

            for res in candidates:
                if self._recovery_cancelled():
                    return False
                if res.startswith("ASRL"):
                    continue

                res_upper = res.upper()
                if not any(v.upper() in res_upper for v in cfg["vid_keywords"]):
                    continue
                if not any(p.upper() in res_upper for p in cfg["pid_keywords"]):
                    continue

                try:
                    self._log_device_latency("Oscilloscope", f"candidate={res}")
                    stage_started = time.perf_counter()
                    inst = rm.open_resource(res)
                    inst.timeout = 1500
                    self._log_device_latency("Oscilloscope", "visa_open_completed", stage_started)
                    if self._recovery_cancelled():
                        with OSC_IO_LOCK:
                            inst.close()
                        return False
                    stage_started = time.perf_counter()
                    with OSC_IO_LOCK:
                        idn = inst.query("*IDN?").strip().upper()
                    self._log_device_latency("Oscilloscope", "idn_validated", stage_started)

                    if not any(kw in idn for kw in cfg["idn_keywords"]):
                        with OSC_IO_LOCK:
                            inst.close()
                        if res == known:
                            try:
                                candidates.extend(self._targeted_visa_discovery(rm, cfg, known))
                            except Exception as exc:
                                print(f"[OSC RECONNECT] fallback enumeration failed: {exc}")
                        continue
                    print("[DEVICE RECONNECT] device=Oscilloscope event=SESSION_VALIDATED", flush=True)

                    stage_started = time.perf_counter()
                    print(f"[TARGETED SCAN] device=Oscilloscope result=VALIDATED resource={res}", flush=True)
                    session = self.publish_session(
                        "oscilloscope", inst, resource_name=res, identity=idn,
                        resource_manager=rm,
                        resource_manager_owner=current.resource_manager_owner or
                            "DeviceMonitor._try_reconnect_oscilloscope",
                        expected_generation=expected_generation,
                    )
                    self._log_device_latency("Oscilloscope", "session_published", stage_started)
                    if session is None:
                        with OSC_IO_LOCK:
                            inst.close()
                        return False
                    print(f"[TARGETED SCAN] device=Oscilloscope result=PUBLISHED generation={session.generation}", flush=True)
                    self._worker.oscilloscope_connection = inst
                    self._worker.device_status["Oscilloscope"] = True
                    if not self._ensure_oscilloscope_listener(inst):
                        print("[DEVICE RECONNECT] device=Oscilloscope event=LISTENER_HANDOFF_PENDING", flush=True)
                        return True
                    print("[DEVICE RECONNECT] device=Oscilloscope event=LISTENER_HANDOFF_COMPLETE", flush=True)
                    return True

                except Exception:
                    if res == known:
                        try:
                            candidates.extend(self._targeted_visa_discovery(rm, cfg, known))
                        except Exception as exc:
                            print(f"[OSC RECONNECT] fallback enumeration failed: {exc}")
                    continue

        except Exception:
            pass
        return False

    @_serialize_visa_recovery
    def _try_reconnect_dmm(self) -> bool:
        """
        Try the last registered DMM resource first, then discover candidates
        filtered to the DM3068 USB VID/PID before opening them.
        """
        cfg = self.DEVICE_IDENTIFIERS["DMM"]
        current = self.registry.get("dmm")
        if (current.connected and current.handle is not None
                and "DMM (Digital Multimeter)" in self._disconnected_devices):
            print("[DEVICE RECONNECT] device=DMM event=RECOVERY_STARTED source=published-session", flush=True)
            with self._dmm_io_lock():
                self._worker.dmm_connection = current.handle
                self._worker.device_status["DMM (Digital Multimeter)"] = True
                from core import dmm_reader
                dmm_reader._dmm = current.handle
            listener_ready = self._ensure_dmm_listener(current.handle)
            if listener_ready:
                print("[DEVICE RECONNECT] device=DMM event=LISTENER_HANDOFF_COMPLETE", flush=True)
            return listener_ready
        expected_generation = current.generation
        known = current.resource_name
        try:
            import pyvisa
            rm = current.resource_manager or self._dmm_recovery_rm
            if rm is None:
                rm = pyvisa.ResourceManager()
                self._dmm_recovery_rm = rm
            if not self._remove_dead_listener(DeviceType.DMM):
                return False
            candidates = [known] if known else self._targeted_visa_discovery(rm, cfg)
            discovery_done = not bool(known)
            index = 0
            while index < len(candidates):
                if self._recovery_cancelled():
                    return False
                res = candidates[index]
                index += 1
                inst = None
                published = False
                validation_stage = "open_resource"
                try:
                    print("[DEVICE RECONNECT] device=DMM event=RECOVERY_STARTED", flush=True)
                    self._log_device_latency("DMM", f"candidate={res}")
                    stage_started = time.perf_counter()
                    inst = rm.open_resource(res, timeout=3000)
                    inst.timeout = 3000
                    self._log_device_latency("DMM", "visa_open_completed", stage_started)
                    if self._recovery_cancelled():
                        with self._dmm_io_lock():
                            inst.close()
                        return False
                    stage_started = time.perf_counter()
                    with self._dmm_io_lock():
                        validation_stage = "*IDN?"
                        idn = inst.query("*IDN?").strip().upper()
                    self._log_device_latency("DMM", "idn_validated", stage_started)
                    if not all(kw in idn for kw in cfg["idn_keywords"]):
                        raise RuntimeError(f"Unexpected DMM identity at {res}: {idn}")
                    print("[DEVICE RECONNECT] device=DMM event=SESSION_VALIDATED", flush=True)
                    print(f"[TARGETED SCAN] device=DMM result=VALIDATED resource={res}", flush=True)
                    stage_started = time.perf_counter()
                    with self._dmm_io_lock():
                        session = self.publish_session(
                            "dmm", inst, resource_name=res, identity=idn,
                            resource_manager=rm,
                            resource_manager_owner=current.resource_manager_owner or
                                "DeviceMonitor._try_reconnect_dmm",
                            io_lock=self._dmm_io_lock(),
                            expected_generation=expected_generation,
                        )
                        if session is None:
                            inst.close()
                            return False
                        published = True
                        self._worker.dmm_connection = inst
                        self._worker.device_status["DMM (Digital Multimeter)"] = True
                        from core import dmm_reader
                        dmm_reader._dmm = inst
                    self._log_device_latency("DMM", "session_published", stage_started)
                    session = self.registry.get("dmm")
                    print(f"[TARGETED SCAN] device=DMM result=PUBLISHED generation={session.generation}", flush=True)
                    if not self._ensure_dmm_listener(inst):
                        print("[DEVICE RECONNECT] device=DMM event=LISTENER_HANDOFF_PENDING", flush=True)
                        return True
                    print("[DEVICE RECONNECT] device=DMM event=LISTENER_HANDOFF_COMPLETE", flush=True)
                    self._dmm_recovery_rm = None
                    return True
                except Exception as exc:
                    print(f"[DMM RECONNECT] Targeted recovery failed for {res} during {validation_stage}: {exc}")
                    if inst is not None and not published:
                        try:
                            with self._dmm_io_lock():
                                inst.close()
                        except Exception:
                            pass
                    if res == known and not discovery_done:
                        candidates.extend(self._targeted_visa_discovery(rm, cfg, known))
                        discovery_done = True

        except Exception:
            pass
        return False

    def _try_reconnect_stm32(self, force_power_on: bool = False,
                             expected_generation: int | None = None) -> bool:
        """Recover only the ISTJ serial session; never operate the PSU here.

        ``force_power_on`` remains accepted for compatibility with older
        callers. Passive device monitoring must not query or toggle PSU
        channels as a side effect of ISTJ COM recovery.
        """
        if self._shutdown_in_progress:
            print("[MCU Reconnect] Shutdown is active; refusing ISTJ serial recovery")
            return False
        if self._abort_cleanup_pause_active or self._abort_ch3_restore_block:
            return False
        if (expected_generation is not None
                and expected_generation != self._reconnect_generations.get("Microcontroller", 0)):
            print("[DEVICE RECONNECT] device=ISTJ event=STALE_RECOVERY_REJECTED", flush=True)
            return False
        try:
            if not self._remove_dead_listener(DeviceType.MCU):
                print("[MCU Reconnect] Existing ISTJ listener did not quiesce")
                return False
            session_before = self.registry.get("istj")
            job = getattr(self._recovery_context, "job", None)
            if job is not None and not self._reconnect_job_is_current(job):
                return False
            registry_generation = (
                job.registry_generation if job is not None
                else session_before.generation
            )
            print("[DEVICE RECONNECT] device=ISTJ event=RECOVERY_STARTED", flush=True)
            print("[DEVICE RECONNECT] device=ISTJ event=SERIAL_VALIDATION_STARTED", flush=True)
            # sync() owns COM discovery/open, sends the existing protocol
            # frame, validates its response, and publishes the serial owner.
            # It never queries or changes PSU CH3.
            sync_ok = STM32RelayController.sync(expected_generation=registry_generation)
            current = self.registry.get("istj")
            ser = current.handle if current.connected else None
            if (expected_generation is not None
                    and expected_generation != self._reconnect_generations.get("Microcontroller", 0)):
                print("[DEVICE RECONNECT] device=ISTJ event=STALE_RECOVERY_REJECTED", flush=True)
                return False
            serial_usable = bool(ser is not None and getattr(ser, "is_open", False))
            if not serial_usable or current.generation <= registry_generation:
                print(
                    f"[DEVICE RECONNECT] device=ISTJ event=VALIDATION_FAILED "
                    f"reason={getattr(STM32RelayController, '_last_sync_error', '')}", flush=True,
                )
                return False
            if not sync_ok:
                print("[DEVICE RECONNECT] device=ISTJ event=SYNC_FAILED", flush=True)
                return False
            print("[DEVICE RECONNECT] device=ISTJ event=SESSION_VALIDATED", flush=True)
            print("[DEVICE RECONNECT] device=ISTJ event=REGISTRY_PUBLISHED", flush=True)
            if not self._ensure_mcu_listener(ser):
                print("[DEVICE RECONNECT] device=ISTJ event=LISTENER_HANDOFF_PENDING", flush=True)
                return False
            print("[DEVICE RECONNECT] device=ISTJ event=LISTENER_HANDOFF_COMPLETE", flush=True)
            return True
        except Exception as exc:
            print(f"[MCU Reconnect] Serial recovery failed: {type(exc).__name__}: {exc}")
            return False

    def borrow_oscilloscope_handle(self, screen) -> bool:
        """
        Move the live oscilloscope VISA session from DeviceMonitor's
        ownership to screen.osc_conn, without closing/reopening it —
        mirrors the PSU handle borrow. Call once at pre-step, before any
        test code touches the oscilloscope.
        """
        from devices.oscilloscope_connection import OscilloscopeConnection

        raw_inst = getattr(self._worker, "oscilloscope_connection", None)
        if raw_inst is None:
            screen.osc_conn = None
            return False

        self._remove_dead_listener(DeviceType.OSC)
        self._disconnected_devices.discard("Oscilloscope")

        conn = OscilloscopeConnection()
        conn.instrument = raw_inst
        conn.resource_string = getattr(raw_inst, "resource_name", None)

        try:
            from devices.oscilloscope_connection import OSC_IO_LOCK
            with OSC_IO_LOCK:
                idn = raw_inst.query("*IDN?").strip()
            conn.identification = conn._parse_idn_response(idn)
        except Exception:
            conn.identification = None

        screen.osc_conn = conn
        screen.log_signal.emit(
            "[PRE-STEP] Oscilloscope handle borrowed from DeviceMonitor ✓ (listener paused)",
            False,
        )
        return True

    def _try_reconnect_apx(self) -> bool:
        """Run the complete shared APx recovery inside this device job.

        The generic per-device worker owns the attempt through validation and
        publication. Starting a nested QThread here used to report this job as
        finished immediately, which allowed the monitor to schedule another
        APx initialization while the first one was still running.
        """
        if self._suppress_mcu_ui_signals or self._recovery_cancelled():
            return False

        job = getattr(self._recovery_context, "job", None)
        if job is not None and not self._reconnect_job_is_current(job):
            return False

        from devices.apx_analyzer import APX_SESSION_OWNER, reconnect_apx_session
        ok, handle, reason = reconnect_apx_session(
            settle_seconds=7.0,
            should_abort=self._recovery_cancelled,
            force_refresh=False,
        )
        if not ok or handle is None:
            if job is not None:
                job.error = reason
            print(f"[APX Reconnect] failed: {reason} — monitor will retry with backoff", flush=True)
            return False
        if self._recovery_cancelled():
            print("[DEVICE RECONNECT] device=Audio Analyzer event=STALE_RESULT_IGNORED", flush=True)
            return False

        owner = APX_SESSION_OWNER.snapshot()
        session = self.registry.get("audio_analyzer")
        if (not owner.valid or owner.handle is not handle
                or not session.connected or session.handle is not handle):
            print(
                "[DEVICE RECONNECT] device=Audio Analyzer event=STALE_SESSION_REJECTED "
                f"owner_generation={owner.generation} registry_generation={session.generation}",
                flush=True,
            )
            return False
        if not self._ensure_audio_listener():
            if job is not None:
                job.error = "APx session published; waiting for the prior audio listener to stop"
            self._pending_audio_listener = True
            print(
                "[DEVICE RECONNECT] device=Audio Analyzer event=LISTENER_HANDOFF_PENDING",
                flush=True,
            )
            return False
        print(
            "[DEVICE RECONNECT] device=Audio Analyzer event=LISTENER_HANDOFF_COMPLETE "
            "session=published "
            f"owner_generation={owner.generation} registry_generation={session.generation}",
            flush=True,
        )
        return True

    @pyqtSlot(bool, str)
    def _on_apx_reconnect_result(self, ok: bool, reason: str):
        """Main-thread handler. DeviceMonitor owns the state; the UI only
        receives device_reconnected, so a destroyed screen is harmless."""
        self._apx_reconnect_in_progress = False   # failure -> later poll retries
        if not ok:
            print(f"[APX Reconnect] failed: {reason} — will retry on a later poll")
            return
        if self._suppress_mcu_ui_signals:
            # A self test started meanwhile; it relaunches APx itself and
            # _resume_monitor_listeners() restores the listener afterwards.
            print("[APX Reconnect] self test active — deferring listener start")
            return
        if self._shutdown_in_progress or self._shutdown_pending:
            print("[DEVICE MONITOR] device=Audio Analyzer event=STALE_RESULT_IGNORED", flush=True)
            return
        try:
            from devices.apx_analyzer import APX_SESSION_OWNER, get_apx
            state = APX_SESSION_OWNER.snapshot()
            current = self.registry.get("audio_analyzer")
            if (state.handle is None or state.handle is not get_apx()
                    or not state.valid or current.handle is not state.handle
                    or not current.connected):
                print("[DEVICE RECONNECT] device=APx event=STALE_SESSION_REJECTED", flush=True)
                return
        except Exception as exc:
            print(f"[DEVICE RECONNECT] device=APx event=OWNER_VALIDATION_FAILED error={exc}", flush=True)
            return
        # Exactly ONE fresh listener: remove any dead/stale one first.
        if not self._ensure_audio_listener():
            print("[DEVICE RECONNECT] device=APx event=LISTENER_HANDOFF_PENDING", flush=True)
            self._retry_due["Audio Analyzer"] = time.monotonic() + 1.0
            return
        if self._worker is not None:
            self._worker.device_status["Audio Analyzer"] = True
        print("[DEVICE RECONNECT] device=APx event=SESSION_VALIDATED", flush=True)
        print("[DEVICE RECONNECT] device=APx event=REGISTRY_PUBLISHED", flush=True)
        print("[DEVICE RECONNECT] device=APx event=LISTENER_HANDOFF_COMPLETE", flush=True)
        self._complete_reconnect_after_listener_handoff("Audio Analyzer")
        print("[APX Reconnect] Audio Analyzer reconnected ✓")

    def _on_apx_thread_finished(self, thread):
        # Defensive: clear the guard even if the thread died without emitting.
        # The thread reference is dropped only after Qt says it has finished.
        if thread is self._apx_reconnect_thread:
            self._apx_reconnect_thread = None
            self._apx_reconnect_in_progress = False
        if self._shutdown_pending:
            self._poll_shutdown_workers()

    @pyqtSlot()
    def _on_apx_reconnect_finished(self):
        self._on_apx_thread_finished(self.sender())

    # ------------------------------------------------------------------
    # Utilities
    # ------------------------------------------------------------------
    def _open_stm32_serial(self):
        """
        Open a serial handle for the MCU via the ONE authoritative port
        resolver, STM32RelayController.get_cached_or_discover_port() —
        no independent comports() scan here anymore. This makes the
        screen's notion of "the ISTJ port" and the relay controller's
        _cached_port the SAME cache (Req #3/#8/#9): a full USB enumeration
        only happens when that cache is actually invalid, and it benefits
        every caller of this method identically — start_all(),
        refresh_for_self_test(), _restart_mcu_listener(),
        _try_reconnect_stm32() — with zero changes to any of them.
        """
        import serial

        cfg = self.DEVICE_IDENTIFIERS["MCU"]
        central = self.registry.get("istj")
        if (central.connected and central.handle is not None
                and getattr(central.handle, "is_open", False)
                and getattr(central.handle, "port", None) == central.resource_name):
            if STM32RelayController._session_registry is self.registry:
                STM32RelayController.publish_validated_connection(
                    central.handle, central.resource_name,
                )
            return central.handle

        port = STM32RelayController.get_cached_or_discover_port()
        if port is None:
            return None

        # ── Reuse STM32RelayController's own persistent connection if
        # it's already open on this exact port, instead of opening a
        # SECOND independent serial.Serial handle. A COM port is
        # exclusive-access at the OS level — a second concurrent open on
        # the same port from this same process fails every time with a
        # busy/access-denied error, and the old code below mistook that
        # failure for "device not present", invalidating _cached_port on
        # an already-healthy, already-connected controller. This is the
        # actual cause of "COM port not visible yet — will retry" firing
        # forever even while ISTJ is genuinely connected.
        shared = STM32RelayController._default_state_conn
        if (shared is not None and getattr(shared, "is_open", False)
                and getattr(shared, "port", None) == port):
            return shared

        try:
            ser = serial.Serial(port, cfg["baud"], timeout=1)
            if ser.isOpen():
                return ser
        except Exception:
            # Re-check the shared connection once more before giving up —
            # a race where sync() opened _default_state_conn a moment
            # after get_cached_or_discover_port() ran above would land
            # here. Only invalidate the cache if there's truly no live
            # connection to fall back on.
            shared = STM32RelayController._default_state_conn
            if (shared is not None and getattr(shared, "is_open", False)
                    and getattr(shared, "port", None) == port):
                return shared
            # Cached port existed but couldn't actually be opened (claimed
            # elsewhere, or genuinely gone) — invalidate so the NEXT call
            # re-discovers instead of retrying the same dead port forever.
            STM32RelayController._cached_port = None

        return None
    
    def _restart_mcu_listener(self, worker=None) -> bool:
        """
        Remove any existing MCU listener and start a brand-new STM32Listener
        on a freshly opened serial handle. This is the ONLY place besides
        _try_reconnect_stm32() that is allowed to create an STM32Listener —
        used by SelfTestWorker's pre-step after it power-cycles CH3 and does
        its own raw ISTJ sync, so DeviceMonitor regains ownership of MCU
        connectivity monitoring afterward instead of being left with none.

        Never call this while an MCU listener you still want is running —
        it always removes-then-recreates.
        """
        worker = worker or self._worker
        if worker is None:
            return False

        self._remove_dead_listener(DeviceType.MCU)

        ser = self._open_stm32_serial()
        if ser is None:
            return False

        if not self.publish_istj_session(ser):
            return False

        self._start(STM32Listener(
            ser, psu_inst=getattr(worker, "psu_inst", None),
            psu_lock=self._psu_lock, psu_owner=worker,
        ))
        # _set_mcu_status also fires device_reconnected — without it the
        # screen's card never learns the sync succeeded.
        self._set_mcu_status(worker, True, "ISTJ listener restarted")
        return True
    
    def _set_mcu_status(self, worker, connected: bool, reason: str = "") -> None:
        """
        ...
        While a self-test PRE-STEP owns CH3/ISTJ (_suppress_mcu_ui_signals
        is True), the transition is still tracked in device_status/
        _disconnected_devices as before — callers that read those directly
        keep working — but the signal itself is deferred to
        resume_mcu_ui_signals() instead of firing immediately, so the
        equipment screen doesn't flicker mid-test.
        """
        if worker is not None:
            worker.device_status["Microcontroller"] = connected
        if connected:
            was_down = "Microcontroller" in self._disconnected_devices
            self._disconnected_devices.discard("Microcontroller")
            if was_down:
                if self._suppress_mcu_ui_signals:
                    self._mcu_ui_signal_pending = ("reconnected", None)
                elif (self._psu_reconnect_cycle_active
                      and not self._psu_reconnect_toast_emitted):
                    self._mcu_reconnect_waiting_for_psu = True
                    print(
                        "[DEVICE RECONNECT] ISTJ toast deferred until PSU reconnect toast starts",
                        flush=True,
                    )
                else:
                    self.device_reconnected.emit("Microcontroller")
        else:
            was_up = "Microcontroller" not in self._disconnected_devices
            self._disconnected_devices.add("Microcontroller")
            if was_up:
                final_reason = reason or "PSU Channel 3 is OFF"
                if self._suppress_mcu_ui_signals:
                    self._mcu_ui_signal_pending = ("disconnected", final_reason)
                else:
                    self.device_disconnected.emit("Microcontroller", final_reason)

    def resume_mcu_ui_signals(self):
        """
        Stop suppressing Microcontroller status signals and replay the
        single most recent transition recorded while suppressed, if any.
        Call this whenever a self-test that owned CH3/ISTJ finishes —
        normally (SelfTestWorker's own finally) or aborted (SelfTestDialog's
        _resume_listeners_after_abort(), which is the only place that can
        still run after a hard terminate() skipped the worker's own
        cleanup). Idempotent — a second call with nothing pending is a
        no-op, so it's always safe to call defensively.
        """
        self._suppress_mcu_ui_signals = False
        pending = self._mcu_ui_signal_pending
        self._mcu_ui_signal_pending = None
        if pending is None:
            return
        kind, reason = pending
        if kind == "reconnected":
            self.device_reconnected.emit("Microcontroller")
        else:
            self.device_disconnected.emit("Microcontroller", reason)
