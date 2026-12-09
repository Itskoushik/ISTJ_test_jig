from PyQt5.QtCore import QThread, pyqtSignal
import time
import math
import numbers
from threading import Event, Lock
from devices.device_types import DeviceType
from psu.psu_transactions import run_psu_transaction
    
class DeviceListener(QThread):
    disconnected = pyqtSignal(DeviceType, str)

    def __init__(self, device_type, poll_ms=1000):
        super().__init__()
        self.device_type = device_type
        self.poll_ms = poll_ms
        self._running = True
        self._paused = False
        self._polling = False
        self._poll_state_lock = Lock()
        self._poll_finished = Event()
        self._poll_finished.set()

    def stop(self):
        self._running = False
        self.requestInterruption()

    def _acquire_poll_lock(self, lock, interval=0.1) -> bool:
        """Wait for a shared I/O lock without making stop() wait behind it."""
        acquire = getattr(lock, "acquire", None)
        if not callable(acquire):
            # Preserve the context-manager lock adapters used by integrations
            # and tests. Real application locks expose timed acquire below.
            lock.__enter__()
            self._poll_lock_context_managed = True
            return True
        self._poll_lock_context_managed = False
        while self._running and not self.isInterruptionRequested():
            try:
                if acquire(timeout=interval):
                    return True
            except TypeError:
                # Compatibility for lock-like wrappers without timed acquire.
                if acquire(False):
                    return True
        return False

    def _release_poll_lock(self, lock):
        if getattr(self, "_poll_lock_context_managed", False):
            self._poll_lock_context_managed = False
            lock.__exit__(None, None, None)
            return
        lock.release()

    @staticmethod
    def _bounded_idn_query(resource, timeout_ms):
        """Ensure monitor probes never inherit an infinite/huge VISA timeout."""
        missing = object()
        try:
            previous_timeout = resource.timeout
        except Exception:
            previous_timeout = missing

        changed = False
        if previous_timeout is not missing:
            if previous_timeout is None:
                value = math.inf
            elif isinstance(previous_timeout, numbers.Real):
                value = float(previous_timeout)
            else:
                value = None
            if value is not None:
                if not math.isfinite(value) or value > timeout_ms:
                    resource.timeout = timeout_ms
                    changed = True
        try:
            return resource.query("*IDN?")
        finally:
            if changed:
                resource.timeout = previous_timeout

    def _begin_poll(self) -> bool:
        with self._poll_state_lock:
            if self._paused:
                return False
            self._polling = True
            self._poll_finished.clear()
            return True

    def _end_poll(self):
        with self._poll_state_lock:
            self._polling = False
            self._poll_finished.set()

    def pause(self, timeout: float = 10.0, abort_event=None) -> bool:
        with self._poll_state_lock:
            self._paused = True
            if not self._polling:
                return True
        remaining = timeout
        while remaining > 0:
            if abort_event is not None and abort_event.is_set():
                return False
            interval = min(0.05, remaining)
            if self._poll_finished.wait(interval):
                return True
            remaining -= interval
        return self._poll_finished.is_set()

    def resume(self):
        with self._poll_state_lock:
            self._paused = False


class PSUListener(DeviceListener):
    def __init__(self, psu_inst, psu_lock, psu_owner=None):
        super().__init__(DeviceType.PSU, 700)
        self.psu_inst = psu_inst
        self.psu_lock = psu_lock
        self.psu_owner = psu_owner
        # DeviceMonitor assigns the registry generation when this listener is
        # attached. Capture both values when a failure is detected so a queued
        # signal cannot retire a later recovered session after this listener
        # has been rebound.
        self.registry_generation = None
        self.disconnect_handle = None
        self.disconnect_generation = None
        self.fail_count = 0   # 👈 important

    # AFTER
    def run(self):
        just_resumed = True
        while self._running:
            if self._paused:
                just_resumed = True
                self.msleep(200)
                continue
            # Longer settle specifically on the very first pass after a
            # pause/resume cycle (e.g. right after set_default_states()'s
            # relay sweep) — 300ms is fine for steady-state polling but is
            # too short right after a burst of STM32 serial traffic on
            # systems where the PSU shares a USB hub with the relay
            # controller. Steady-state polling keeps the original 300ms so
            # this doesn't slow down normal operation.
            self.msleep(1200 if just_resumed else 300)
            just_resumed = False
            if not self._begin_poll():   # recheck after settle
                continue
            try:
                resp = run_psu_transaction(
                    self.psu_owner, self.psu_lock, None,
                    lambda inst: inst.query("*IDN?"),
                    on_session=lambda inst: setattr(self, "psu_inst", inst),
                )
                self._end_poll()
                if not resp:
                    raise Exception("Empty IDN")
                self.fail_count = 0

            except Exception as e:
                self._end_poll()
                self.fail_count += 1
                # One isolated VISA timeout is transient. A second adjacent
                # failure reports a communication loss; a Windows PnP removal
                # bypasses this threshold through DeviceMonitor.
                if self.fail_count < 2:
                    self.msleep(self.poll_ms)
                    continue
                self.disconnect_handle = self.psu_inst
                self.disconnect_generation = self.registry_generation
                self.disconnected.emit(
                    DeviceType.PSU,
                    "Power Supply disconnected (USB/VISA lost)"
                )
                return
            self.msleep(self.poll_ms)




class STM32Listener(DeviceListener):
    # Consecutive *query-exception* failures required before we treat CH3
    # as actually off. A single VISA hiccup while the PSU handle is busy
    # (e.g. self-test writing to another channel at the same instant) must
    # not be mistaken for the board being de-powered.
    CH3_FAIL_THRESHOLD = 3

    # Consecutive OS-level failures (serial handle closed / COM port not
    # listed) required before treating the board as actually disconnected.
    # Right after a self-test's CH3 power-cycle, the port can briefly not
    # enumerate or the OS's port list can momentarily miss it for a single
    # poll — that used to fire "disconnected" (and the reconnect that
    # follows a poll later fired "reconnected"), producing a rapid
    # disconnect/reconnect toast flicker.
    OS_CHECK_FAIL_THRESHOLD = 3

    def __init__(self, serial_port, psu_inst=None, psu_lock=None, psu_owner=None):
        super().__init__(DeviceType.MCU, 800)
        self.ser = serial_port
        self.psu_inst = psu_inst
        self.psu_lock = psu_lock
        self.psu_owner = psu_owner
        self.ch3_fail_count = 0
        self.os_check_fail_count = 0

    def _psu_ch3_is_on(self) -> bool:
        if self.psu_owner is None or self.psu_lock is None:
            return True  # no PSU handle wired at all — this is a wiring issue, not a device state
        try:
            resp = run_psu_transaction(
                self.psu_owner, self.psu_lock, None,
                lambda inst: inst.query(":OUTP? CH3").strip().upper(),
                on_session=lambda inst: setattr(self, "psu_inst", inst),
            )
            # A real, successful reply is authoritative — reset the
            # failure streak, and if it says OFF, report OFF immediately.
            # This keeps the "OFF is safety-critical" behavior intact.
            self.ch3_fail_count = 0
            return resp in ("1", "ON")
        except Exception:
            # Query itself failed (VISA busy/timeout/etc) — this is NOT a
            # confirmed "CH3 is off", just a failed attempt to check. Only
            # escalate to "not connected" after several of these in a row.
            self.ch3_fail_count += 1
            if self.ch3_fail_count < self.CH3_FAIL_THRESHOLD:
                return True
            return False

    def run(self):
        while self._running:
            if self._paused:
                self.msleep(200)
                continue
            self.msleep(300)   # settle delay — lets port stabilize after resume
            if not self._begin_poll():
                continue
            try:
                # ── ISTJ Controller is only "connected" while PSU CH3 is ON ──
                if not self._psu_ch3_is_on():
                    raise Exception("PSU Channel 3 is OFF")

                # OS-level disconnect — cheapest check, no serial traffic
                if not self.ser.isOpen():
                    raise Exception("Serial port closed")

                # Check port still exists at OS level
                import serial.tools.list_ports
                available = [p.device for p in serial.tools.list_ports.comports()]
                if self.ser.port not in available:
                    raise Exception("COM port vanished from OS")

                # A clean pass resets the OS-level failure streak — only a
                # run of consecutive failures is treated as a real disconnect.
                self._end_poll()
                self.os_check_fail_count = 0

            except Exception as e:
                self._end_poll()
                self.os_check_fail_count += 1
                if self.os_check_fail_count < self.OS_CHECK_FAIL_THRESHOLD:
                    # Not enough consecutive failures yet to trust this as
                    # a genuine disconnect — likely a transient USB
                    # re-enumeration hiccup. Keep polling instead of
                    # emitting immediately.
                    self.msleep(self.poll_ms)
                    continue
                try:
                    if self.ser and self.ser.is_open:
                        from core.stm32_commands import STM32RelayController
                        if self.ser is not STM32RelayController._default_state_conn:
                            self.ser.close()
                except Exception:
                    pass
                self.disconnected.emit(
                    DeviceType.MCU,
                    f"ISTJ CONTROLLER disconnected ({e})"
                )
                return
            self.msleep(self.poll_ms)

class OscilloscopeListener(DeviceListener):
    def __init__(self, visa_resource):
        super().__init__(DeviceType.OSC, 700)
        self.resource = visa_resource
        self.fail_count = 0

    def run(self):
        while self._running:
            if self._paused:
                self.msleep(200)
                continue
            self.msleep(300)   # settle delay — lets new VISA handle stabilize after resume
            if not self._begin_poll():
                continue
            acquired = False
            failure = None
            try:
                from devices.oscilloscope_connection import OSC_IO_LOCK
                if not self._acquire_poll_lock(OSC_IO_LOCK):
                    return
                acquired = True
                resp = self._bounded_idn_query(self.resource, timeout_ms=5000)
                if not resp:
                    failure = RuntimeError("Empty IDN")
            except Exception as exc:
                failure = exc
            finally:
                if acquired:
                    try:
                        self._release_poll_lock(OSC_IO_LOCK)
                    except Exception:
                        pass
                self._end_poll()
            if not self._running or self.isInterruptionRequested():
                return
            if failure is not None:
                self.fail_count += 1
                if self.fail_count < 2:
                    self.msleep(self.poll_ms)
                    continue
                self.disconnected.emit(
                    DeviceType.OSC,
                    "Oscilloscope disconnected (VISA lost)"
                )
                return
            self.fail_count = 0
            self.msleep(self.poll_ms)


class DMMListener(DeviceListener):
    def __init__(self, visa_resource, io_lock=None, session_provider=None):
        super().__init__(DeviceType.DMM, 700)
        self.resource = visa_resource
        self.fail_count = 0
        self.session_provider = session_provider
        if io_lock is None:
            # Keep generic DMM workflows coordinated with the reader too.
            # Import at construction time to avoid a module import cycle.
            from core import dmm_reader
            io_lock = dmm_reader._dmm_lock
        self.io_lock = io_lock

    def run(self):
        while self._running:
            if self._paused:
                self.msleep(200)
                continue
            self.msleep(300)   # settle delay — lets new VISA handle stabilize after resume
            if not self._begin_poll():
                continue
            acquired = False
            failure = None
            try:
                if not self._acquire_poll_lock(self.io_lock):
                    return
                acquired = True
                if self.session_provider is not None:
                    session = self.session_provider()
                    if (not session.connected
                            or session.handle is not self.resource):
                        return
                resp = self._bounded_idn_query(self.resource, timeout_ms=3000)
                if not resp:
                    failure = RuntimeError("Empty IDN")
            except Exception as exc:
                failure = exc
            finally:
                if acquired:
                    try:
                        self._release_poll_lock(self.io_lock)
                    except Exception:
                        pass
                self._end_poll()
            if not self._running or self.isInterruptionRequested():
                return
            if failure is not None:
                self.fail_count += 1
                if self.fail_count < 2:
                    self.msleep(self.poll_ms)
                    continue
                self.disconnected.emit(
                    DeviceType.DMM,
                    "DMM disconnected (VISA lost)"
                )
                return
            self.fail_count = 0
            self.msleep(self.poll_ms)


class AudioAnalyzerListener(DeviceListener):
    def __init__(self):
        super().__init__(DeviceType.AUDIO, 900)

    def run(self):
        fail_count = 0
        while self._running:
            if self._paused:
                self.msleep(200)
                continue
            self.msleep(300)   # settle delay — lets new VISA handle stabilize after resume
            if not self._begin_poll():
                continue
            try:
                from devices.apx_analyzer import apx_session_health
                state, _version, apx = apx_session_health()
                if state != "healthy" or apx is None:
                    raise Exception(f"APx automation session is not healthy ({state})")
                self._end_poll()
                fail_count = 0
            except Exception:
                self._end_poll()
                fail_count += 1
                if fail_count < 3:
                    self.msleep(self.poll_ms)
                    continue
                self._running = False
                self.disconnected.emit(
                    DeviceType.AUDIO,
                    "Audio Analyzer disconnected (APx DLL lost)"
                )
                return

            self.msleep(self.poll_ms)

# ===============================================================================
