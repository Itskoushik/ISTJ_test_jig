import sys

# Direct source launches install logging before Qt, Python.NET, or hardware
# imports. Packaged launches use launcher.py for the same earlier boundary.
if __name__ == "__main__":
    from core.bootstrap_logging import install_startup_logging
    install_startup_logging()
from pathlib import Path
import time
from PyQt5.QtGui import QIcon
from PyQt5.QtCore import QEvent, QThread, QTimer, Qt, pyqtSignal, qInstallMessageHandler
from PyQt5.QtWidgets import (
    QApplication, QDialog, QMainWindow, QMessageBox, QWidget
)
from psu.psu_transactions import run_psu_transaction
from devices.apx_analyzer import close_apx
from screens.login_screen import LoginScreen
from screens.connection_screen import ConnectionScreen
from screens.test_selection_screen import TestSelectionScreen
from screens.test_reports_screen import TestReportsScreen
from screens.equipment_self_check_screen import EquipmentSelfCheckScreen
from screens.full_test_screen import FullTestScreen
from core.paths import *
from core.navigation import is_live_widget
from core.crash_diagnostics import event as crash_event, track_worker, install_crash_diagnostics
from dialogs.prereq_check import run_prereq_check, PrereqCheckDialog
import traceback
import pyvisa
import traceback
from types import SimpleNamespace
import weakref

# Crash logging is installed by the executable entry point, not while this
# module is imported. Unit tests and tools import HALApplication without
# starting the GUI, and must not open a user-profile file as an import side
# effect.
_crash_log = None
_previous_qt_message_handler = None


def _diagnostic_attr(obj, name, default=None):
    """Read optional metadata without letting a deleted Qt wrapper raise."""
    try:
        return getattr(obj, name, default)
    except Exception:
        return default


def _diagnostic_psu_owner(app, screen=None):
    try:
        return app._get_psu_owner(screen)
    except Exception:
        return None


def install_crash_logging(log_path=None):
    """Install process crash logging once and return its open stream.

    Errors opening the destination are deliberately allowed to propagate so
    a production startup cannot silently claim crash logging is active.
    """
    global _crash_log, _previous_qt_message_handler
    if _crash_log is not None and not _crash_log.closed:
        return _crash_log

    import faulthandler
    from core.bootstrap_logging import get_startup_log_path
    diagnostic_path = install_crash_diagnostics()
    destination = Path(log_path) if log_path is not None else (get_startup_log_path() or (Path.home() / 'hal_crash.log'))
    stream = open(destination, "a", buffering=1)
    try:
        faulthandler.enable(file=stream, all_threads=True)
        _previous_qt_message_handler = qInstallMessageHandler(_qt_msg)
    except Exception:
        stream.close()
        raise
    _crash_log = stream
    crash_event("CRASH_LOGGING_INSTALLED", diagnostic_log=str(diagnostic_path) if diagnostic_path else None,
                faulthandler_log=str(destination))
    return stream


def close_crash_logging():
    """Release crash logging resources safely; repeated calls are harmless."""
    global _crash_log, _previous_qt_message_handler
    import faulthandler
    if _crash_log is None:
        return
    # Stop faulthandler and Qt from retaining the stream before closing it.
    try:
        faulthandler.disable()
    finally:
        qInstallMessageHandler(_previous_qt_message_handler)
        _previous_qt_message_handler = None
        stream, _crash_log = _crash_log, None
        if not stream.closed:
            stream.close()


def _qt_msg(mode, ctx, msg):
    try:
        numeric_mode = int(mode)
        crash_event("QT_FATAL" if numeric_mode == 3 else "QT_MESSAGE",
                    severity=numeric_mode, message=str(msg)[:4000],
                    category=getattr(ctx, "category", None))
        stream = _crash_log
        if stream is not None and not stream.closed:
            stream.write(f"[Qt:{numeric_mode}] {msg}\n")
            stream.flush()
        if numeric_mode == 3:
            from core.crash_diagnostics import _diagnostics
            _diagnostics().flush(0.75)
    except Exception:
        pass


class _SelfTestRefreshThread(QThread):
    """
    Runs DeviceMonitor.refresh_for_self_test() plus the CH3-ON / ISTJ
    boot-grace / sync chain OFF the main thread, so the operator sees
    the Equipment Self Check screen immediately instead of a frozen app
    for ~8-10s. Emits the final worker.device_status dict when done.

    Cancellable via cancel() — checked before every hardware-affecting
    step and in 0.1s slices during the boot-grace wait, so leaving the
    screen mid-refresh doesn't let CH3/ISTJ actions land after the
    operator has already navigated away and turned things off.
    Any exception during the scan emits `failed` instead of hanging
    silently with finished_ok never firing.
    """
    finished_ok = pyqtSignal(dict)
    failed = pyqtSignal(str)
    searching = pyqtSignal()   # NEW — fired right before ISTJ CH3/COM initialization begins

    def __init__(self, monitor, worker, returning_from_test=False):
        super().__init__()
        self.monitor = monitor
        self.worker = worker
        self.returning_from_test = returning_from_test
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        try:
            if self.returning_from_test:
                # Validate/recover only DMM on this path. Other device
                # workflows retain their existing listeners and status.
                if self._cancelled:
                    return
                self.monitor.refresh_dmm_after_test_return(self.worker)
                self.finished_ok.emit(dict(self.worker.device_status))
                return

            self.monitor.refresh_for_self_test(self.worker)

            if self._cancelled:
                return

            from devices.device_types import DeviceType
            from devices.device_listeners import STM32Listener

            psu_inst = None
            # refresh_for_self_test() already did the authoritative CH3 +
            # COM check and set this correctly — if it's already True, CH3
            # was already ON and the port was already found, so there is
            # nothing left to do (Case 1: don't touch CH3 at all).
            mcu_ok = self.worker.device_status.get("Microcontroller", False)

            if not mcu_ok:
                self.searching.emit()   # NEW — screen shows "Searching..." before any hardware touch
                for lst in self.monitor._listeners:
                    try:
                        lst.pause()
                    except Exception:
                        pass

                try:
                    resolved = {}
                    ch3_state = run_psu_transaction(
                        self.worker, self.monitor._psu_lock, None,
                        lambda inst: inst.query(":OUTP? CH3").strip().upper(),
                        on_session=lambda inst: resolved.update(handle=inst),
                    )
                    psu_inst = resolved["handle"]
                except Exception as exc:
                    raise RuntimeError(
                        f"Authoritative PSU CH3 readback failed during Device Monitor recovery: {exc}"
                    ) from exc

                # This is a status refresh, not an explicit ISTJ recovery
                # request. Never energize or reconfigure CH3 here; if CH3 is
                # OFF, leave ISTJ disconnected until its authorized recovery.
                if ch3_state in ("1", "ON"):
                    self.monitor._remove_dead_listener(DeviceType.MCU)   # release the port before polling

                    # Poll for the COM port instead of blocking a fixed 8s —
                    # same 8.0s upper bound as before, but returns as soon as
                    # the port actually appears.
                    ser = None
                    for _ in range(80):
                        if self._cancelled:
                            for lst in self.monitor._listeners:
                                try:
                                    lst.resume()
                                except Exception:
                                    pass
                            return
                        ser = self.monitor._open_stm32_serial()
                        if ser is not None:
                            break
                        time.sleep(0.1)

                    if ser is not None and not self._cancelled:
                        # COM visibility is sufficient for "Connected" — mirrors
                        # DeviceMonitor._try_reconnect_stm32(), which intentionally
                        # skips SYNC for this same reason.
                        from core.stm32_commands import STM32RelayController
                        if ser is not STM32RelayController._default_state_conn:
                            # Only close+reopen a handle we independently
                            # opened. If _open_stm32_serial() gave us
                            # STM32RelayController's shared persistent
                            # connection instead, closing it here would break
                            # relay commands out from under it.
                            ser.close()
                            self.monitor._remove_dead_listener(DeviceType.MCU)
                            ser = self.monitor._open_stm32_serial()
                        if ser is not None and not self._cancelled:
                            self.monitor._start(
                                STM32Listener(
                                    ser, psu_inst=psu_inst, psu_lock=self.monitor._psu_lock,
                                    psu_owner=self.worker,
                                )
                            )
                            mcu_ok = True

                for lst in self.monitor._listeners:
                    try:
                        lst.resume()
                    except Exception:
                        pass

            if self._cancelled:
                return

            self.worker.device_status["Microcontroller"] = mcu_ok
            self.finished_ok.emit(dict(self.worker.device_status))
        except Exception as e:
            if not self._cancelled:
                self.failed.emit(str(e))


def except_hook(exctype, value, tb):
    print("\n REAL ERROR TRACEBACK ")
    traceback.print_exception(exctype, value, tb)

sys.excepthook = except_hook

def _shutdown_psu_channels(channels, existing_psu=None, psu_lock=None,
                           channel_results=None, *, owner=None) -> bool:
    """Turn only the requested outputs OFF and verify them in one transaction."""
    if (owner is None and existing_psu is None) or psu_lock is None:
        print("[PSU] Shutdown refused: registered PSU handle or shared lock is unavailable.")
        return False

    results = {}

    def record_failure(operation, exc, *, channel=None, handle=None):
        crash_event(
            "PSU_SHUTDOWN_OPERATION_FAILED",
            registry=getattr(getattr(owner, "_device_monitor", None), "registry", None),
            owner=owner,
            purpose="verified_disconnect" if tuple(channels) == (3,) else "verified_all_channel_shutdown",
            operation=operation,
            channel=channel,
            handle_id=hex(id(handle)) if handle is not None else None,
            resource_manager_id=(
                hex(id(getattr(owner, "resource_managers", {}).get("psu")))
                if owner is not None and getattr(owner, "resource_managers", {}).get("psu") is not None
                else None
            ),
            exception_type=type(exc).__name__,
            exception_message=str(exc),
            traceback=traceback.format_exc(),
        )

    def shutdown(inst):
        try:
            identity = str(inst.query("*IDN?")).strip()
        except Exception as exc:
            record_failure("query_identity", exc, handle=inst)
            identity = f"<identity query failed: {type(exc).__name__}: {exc}>"
        try:
            resource = getattr(inst, "resource_name", "unknown")
        except Exception as exc:
            record_failure("read_resource_name", exc, handle=inst)
            raise
        for channel in channels:
            command = f"OUTP CH{channel},OFF"
            query = f"OUTP? CH{channel}"
            command_ok = False
            try:
                inst.write(command)
                command_ok = True
            except Exception as exc:
                record_failure("write_output_off", exc, channel=channel, handle=inst)
                command_error = f"{type(exc).__name__}: {exc}"
            try:
                raw = inst.query(query)
                state = str(raw).strip().upper()
                verified = command_ok and state in ("0", "OFF")
                detail = (f"resource={resource!r} identity={identity!r} command={command!r} "
                          f"write_ok={command_ok} {query}={raw!r}")
                if not command_ok:
                    detail += f" write_error={command_error}"
                results[channel] = {
                    "write_succeeded": command_ok, "verified_off": verified,
                    "readback": state, "detail": detail,
                }
                print(f"[PSU] CH{channel} OFF {'verified' if verified else 'NOT verified'}; {detail}")
            except Exception as exc:
                record_failure("read_output_state", exc, channel=channel, handle=inst)
                detail = (
                    f"resource={resource!r} identity={identity!r} command={command!r} write_ok={command_ok} "
                    f"readback=<failed>; {type(exc).__name__}: {exc}"
                )
                if not command_ok:
                    detail += f"; write_error={command_error}"
                results[channel] = {
                    "write_succeeded": command_ok, "verified_off": False,
                    "readback": None, "detail": detail,
                }
                print(f"[PSU] CH{channel} OFF failed; {detail}")

    try:
        run_psu_transaction(owner, psu_lock, existing_psu, shutdown)
    except Exception as exc:
        record_failure("run_authoritative_transaction", exc, handle=existing_psu)
        print(f"[PSU] Authoritative shutdown transaction failed: {type(exc).__name__}: {exc}")
        for channel in channels:
            results.setdefault(channel, {
                "write_succeeded": False,
                "verified_off": False,
                "detail": f"{type(exc).__name__}: {exc}",
            })

    success = all(results.get(channel, {}).get("verified_off", False) for channel in channels)
    if channel_results is not None:
        channel_results.update(results)
    scope = "CH3-only" if tuple(channels) == (3,) else "three-channel"
    print(f"[PSU] {scope} shutdown {'verified' if success else 'FAILED'}")
    return success


def shutdown_psu_ch3(existing_psu=None, psu_lock=None, channel_results=None, *, owner=None) -> bool:
    """Turn OFF and verify only CH3, preserving CH1 and CH2 output states."""
    return _shutdown_psu_channels((3,), existing_psu, psu_lock, channel_results, owner=owner)


def shutdown_psu_all_channels(existing_psu=None, psu_lock=None, channel_results=None, *, owner=None) -> bool:
    """Explicitly turn OFF and verify CH1, CH2, and CH3."""
    return _shutdown_psu_channels((1, 2, 3), existing_psu, psu_lock, channel_results, owner=owner)


def shutdown_psu_all_channels_best_effort(existing_psu=None, psu_lock=None,
                                          channel_results=None, *, owner=None) -> bool:
    """Send one channel-specific OFF write per output, without readback queries."""
    from psu.psu_transactions import run_psu_transaction

    if (owner is None and existing_psu is None) or psu_lock is None:
        reason = "PSU session or shared lock unavailable; OFF commands could not be sent. Physical output state is unknown."
        print(f"[PSU] Application exit: {reason}")
        for channel in (1, 2, 3):
            results = {
                channel: {
                    "command_attempted": False, "write_succeeded": False,
                    "verified_off": False, "verification_performed": False,
                    "detail": reason,
                }
            }
            if channel_results is not None:
                channel_results.update(results)
            crash_event(
                "PSU_EXIT_OFF_COMMAND_NOT_SENT", resource_key="psu", owner=owner,
                channel=channel, command=f"OUTP CH{channel},OFF",
                reason=reason, verified_off=False,
            )
        return False

    results = {}

    def switch_off(inst):
        for channel in (1, 2, 3):
            command = f":OUTP CH{channel},OFF"
            crash_event(
                "PSU_EXIT_OFF_COMMAND_STARTED", resource_key="psu", owner=owner,
                handle_id=hex(id(inst)), channel=channel, command=command,
                verification_performed=False,
            )
            try:
                inst.write(command)
                results[channel] = {
                    "command_attempted": True,
                    "write_succeeded": True,
                    "verified_off": False,
                    "verification_performed": False,
                    "detail": "OFF command sent; output state not queried by configuration",
                }
                print(f"[PSU] Application exit CH{channel} OFF command sent (no readback)")
                crash_event(
                    "PSU_EXIT_OFF_COMMAND_COMPLETED", resource_key="psu", owner=owner,
                    handle_id=hex(id(inst)), channel=channel, command=command,
                    write_succeeded=True, verified_off=False,
                    verification_performed=False,
                )
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                results[channel] = {
                    "command_attempted": True,
                    "write_succeeded": False,
                    "verified_off": False,
                    "verification_performed": False,
                    "detail": detail,
                }
                print(f"[PSU] Application exit CH{channel} OFF write failed; {detail}")
                crash_event(
                    "PSU_EXIT_OFF_COMMAND_FAILED", resource_key="psu", owner=owner,
                    handle_id=hex(id(inst)), channel=channel, command=command,
                    write_succeeded=False, verified_off=False,
                    verification_performed=False,
                    exception_type=type(exc).__name__, exception_message=str(exc),
                )

    try:
        with psu_lock:
            inst = getattr(owner, "psu_inst", None) if owner is not None else existing_psu
            if inst is None:
                raise RuntimeError("The published PSU session is unavailable")
            if existing_psu is not None and inst is not existing_psu:
                raise RuntimeError("The PSU owner changed before application-close OFF writes")
            switch_off(inst)
    except Exception as exc:
        print(f"[PSU] Application exit OFF command transaction unavailable: {type(exc).__name__}: {exc}")
        for channel in (1, 2, 3):
            results.setdefault(channel, {
                "command_attempted": False, "write_succeeded": False,
                "verified_off": False, "verification_performed": False,
                "detail": f"{type(exc).__name__}: {exc}",
            })
            if not results[channel].get("command_attempted"):
                crash_event(
                    "PSU_EXIT_OFF_COMMAND_NOT_SENT", resource_key="psu", owner=owner,
                    channel=channel, command=f"OUTP CH{channel},OFF",
                    exception_type=type(exc).__name__, exception_message=str(exc),
                    verified_off=False,
                )
    if channel_results is not None:
        channel_results.update(results)
    commands_sent = all(results.get(ch, {}).get("write_succeeded", False) for ch in (1, 2, 3))
    print("[PSU] Application exit: CH1/CH2/CH3 OFF commands sent; no output readback performed."
          if commands_sent else "[PSU] Application exit: one or more OFF writes failed; output state was not queried.")
    return commands_sent


class PSUShutdownThread(QThread):
    def __init__(self, psu, psu_lock, monitor=None, active_screen=None, owner=None,
                 coordinator_workers=(), purpose="exit"):
        super().__init__()
        self.psu = psu
        self.psu_lock = psu_lock
        self.monitor = monitor
        self.active_screen = active_screen
        self.owner = owner
        self.coordinator_workers = tuple(coordinator_workers)
        self.purpose = purpose
        self.success = False
        self.diagnostic = ""
        self.already_disconnected = False
        self.verified_off = False
        self.shutdown_state = "pending"
        self.channel_results = {}
        self.apx_shutdown_verified = False
        self.apx_shutdown_diagnostic = ""

    def _recover_and_verify_exit_shutdown(self, previous_handle, psu_lock):
        """Try a separately validated PSU session without retiring the owner handle.

        Keep the current session published until the candidate has confirmed
        CH1, CH2, and CH3 OFF. The failed handle remains available on the owner
        for process teardown and postmortem diagnosis.
        """
        owner = self.owner
        if owner is None or psu_lock is None:
            return False, "No authoritative PSU owner is available for recovery."
        managers = getattr(owner, "resource_managers", None)
        manager = managers.get("psu") if isinstance(managers, dict) else None
        resource = getattr(owner, "psu_connection", None) or getattr(
            previous_handle, "resource_name", None,
        )
        if manager is None or not resource:
            return False, "Saved PSU resource or VISA manager is unavailable for targeted recovery."

        from psu.psu_transactions import get_psu_recovery_lock
        recovery_lock = get_psu_recovery_lock(owner, psu_lock)
        with recovery_lock:
            with psu_lock:
                current = getattr(owner, "psu_inst", None)
                if current is not previous_handle:
                    return False, "PSU owner changed during shutdown; replacement was not attempted."

                from psu.psu_helpers import open_fresh_dp832_session
                candidates = [(manager, "registered VISA manager")]
                last_error = "No validated DP832 candidate was available."
                candidate_index = 0
                while candidate_index < len(candidates):
                    candidate_manager, manager_label = candidates[candidate_index]
                    candidate_index += 1
                    candidate = None
                    try:
                        candidate, candidate_resource, identity = open_fresh_dp832_session(
                            candidate_manager,
                            psu_lock,
                            preferred_resource=resource,
                            expected_identity=getattr(owner, "psu_identity", None),
                            lock_held=True,
                            targeted_discovery=True,
                        )
                        candidate_results = {}
                        verified = _shutdown_psu_channels(
                            (1, 2, 3), candidate, psu_lock, candidate_results,
                        )
                        if not verified:
                            last_error = (
                                f"{manager_label} candidate {candidate_resource!r} did not "
                                f"verify all outputs OFF: {candidate_results!r}"
                            )
                            try:
                                candidate.close()
                            except Exception:
                                pass
                            continue

                        # Keep the previous object for diagnostics; publish the
                        # replacement only after it has proven every output OFF.
                        owner.previous_psu_inst = previous_handle
                        publish = getattr(owner, "publish_psu_session", None)
                        if callable(publish):
                            publish(
                                candidate,
                                "Application exit validated replacement PSU and verified all outputs OFF",
                                resource_name=candidate_resource,
                                identity=identity,
                                resource_manager=candidate_manager,
                            )
                        else:
                            owner.psu_inst = candidate
                            owner.psu_connection = candidate_resource
                            owner.psu_identity = identity
                            managers["psu"] = candidate_manager
                        self.psu = candidate
                        self.channel_results = candidate_results
                        print(
                            f"[PSU EXIT RECOVERY] Recovered with {manager_label}; "
                            f"all channels verified OFF; old_handle={id(previous_handle)} "
                            f"new_handle={id(candidate)}"
                        )
                        crash_event(
                            "PSU_EXIT_RECOVERY_VERIFIED", screen=self.active_screen,
                            resource_key="psu", owner=owner,
                            previous_handle_id=hex(id(previous_handle)),
                            replacement_handle_id=hex(id(candidate)),
                            resource_name=candidate_resource,
                            verified_off=True, channel_results=candidate_results,
                        )
                        return True, "Replacement PSU session verified all channels OFF."
                    except Exception as exc:
                        last_error = f"{manager_label}: {type(exc).__name__}: {exc}"
                        print(f"[PSU EXIT RECOVERY] {last_error}")
                        if candidate is not None:
                            try:
                                candidate.close()
                            except Exception:
                                pass
                        if candidate_index == 1:
                            try:
                                from devices import power_supply
                                fresh_manager = power_supply.recover_resource_manager()
                                if fresh_manager is not manager:
                                    candidates.append((fresh_manager, "recovered VISA manager"))
                            except Exception as manager_error:
                                print(
                                    "[PSU EXIT RECOVERY] Could not prepare a fresh VISA manager: "
                                    f"{type(manager_error).__name__}: {manager_error}"
                                )
                return False, last_error

    def run(self):
        # Early exits (such as an unavailable PSU session) must still leave a
        # well-defined result for the shutdown exception handler.
        verified_off = False
        monitor_paused = False
        monitor = self.monitor
        shutdown_stage = "cancel_consumers"
        shutdown_commands_started = False
        prior_monitor_shutdown_state = None
        prior_monitor_ch3_block = None
        try:
            screen = self.active_screen
            for worker in self.coordinator_workers:
                cancel = getattr(worker, "cancel", None)
                if callable(cancel):
                    cancel()
            if screen is not None:
                abort_event = getattr(screen, "abort_event", None)
                if abort_event is not None:
                    abort_event.set()
                # Prevent a PSU reconnect already in progress from restoring
                # CH1/CH3 after this shutdown transaction succeeds.
                screen._psu_shutdown_in_progress = True
                screen._disconnect_in_progress = True
                screen._reconnect_generation = getattr(screen, "_reconnect_generation", 0) + 1
                for event_name in ("operator_event", "_operator_event", "_psu_ready_event", "_abort_pending_event"):
                    event = getattr(screen, event_name, None)
                    if event is not None:
                        event.set()
                reconnect_event = getattr(screen, "_reconnect_event", None)
                if reconnect_event is not None:
                    reconnect_event.set()
                cancel_inspection = getattr(screen, "_cancel_inspection_pause", None)
                if callable(cancel_inspection):
                    cancel_inspection()
                # Initialization can still be creating the PSU worker, so
                # wait for it first and then read the final worker reference.
                init = getattr(screen, "init_thread", None)
                if init is not None and init is not QThread.currentThread() and init.isRunning():
                    if not init.wait(12000):
                        raise RuntimeError("Initialization worker did not stop for application shutdown")
                workers = [
                    getattr(screen, name, None)
                    for name in (
                        "worker", "psu_thread", "_worker", "_completion_cleanup_thread",
                        "_abort_worker", "_disconnect_cleanup_thread", "_disconnect_worker",
                    )
                ]
                if self.owner is not None:
                    workers.append(self.owner)
                workers.extend(self.coordinator_workers)
                for worker in workers:
                    request_shutdown = getattr(worker, "request_shutdown", None)
                    if callable(request_shutdown):
                        request_shutdown()
                    if worker is not None and worker is not QThread.currentThread():
                        try:
                            running = worker.isRunning()
                        except (AttributeError, RuntimeError):
                            running = False
                        if running:
                            timeout_ms = 45000 if callable(request_shutdown) else 12000
                            if not worker.wait(timeout_ms):
                                raise RuntimeError(
                                    "Active connection/PSU worker did not stop for application shutdown"
                                )
                reconnect_lock = getattr(screen, "_reconnect_lock", None)
                if reconnect_lock is not None:
                    acquired = reconnect_lock.acquire(timeout=12.0)
                    if not acquired:
                        raise RuntimeError("PSU reconnect did not stop for application shutdown")
                    reconnect_lock.release()
                stop_monitoring = getattr(screen, "stop_voltage_monitoring", None)
                if callable(stop_monitoring):
                    stop_monitoring(wait_for_exit=True)
            if monitor is not None:
                prior_monitor_shutdown_state = getattr(monitor, "_shutdown_in_progress", False)
                prior_monitor_ch3_block = getattr(monitor, "_abort_ch3_restore_block", False)
                # Block CH3 restoration before asking the timer owner to cross
                # its pause barrier; an already queued recovery slot will see
                # this flag and exit before issuing an ON command.
                monitor._shutdown_in_progress = True
                monitor._abort_ch3_restore_block = True
                # Quiesce polling and listener I/O before touching the shared
                # handle. The timer has already been stopped on its owner thread.
                if not monitor.pause_for_self_test():
                    raise RuntimeError("Device Monitor could not quiesce PSU listeners")
                monitor_paused = True
                shutdown_stage = "stop_device_monitor_listeners"
                for listener in tuple(getattr(monitor, "_listeners", ())):
                    listener.stop()
                for listener in tuple(getattr(monitor, "_listeners", ())):
                    if not listener.wait(5000):
                        raise RuntimeError("A Device Monitor listener did not stop")
            shutdown_stage = "resolve_authoritative_psu_session"
            psu, psu_lock, resolution = self._resolve_psu_session()
            if psu is None:
                self.verified_off = False
                if self.purpose == "exit":
                    self.success = True  # shutdown coordination is complete; hardware state remains unknown
                    self.shutdown_state = "commands_unavailable_unverified"
                    self.diagnostic = (resolution or "PSU session unavailable.") + " OFF commands could not be sent; physical output state is unknown. Application will close."
                    if self.owner is not None:
                        self.owner._psu_shutdown_unverified = True
                        self.owner._psu_shutdown_verified_off = False
                    print(f"[PSU] {self.diagnostic}")
                    crash_event(
                        "PSU_EXIT_OFF_COMMANDS_UNAVAILABLE", screen=self.active_screen,
                        resource_key="psu", owner=self.owner,
                        reason=self.diagnostic, verified_off=False,
                    )
                    if monitor_paused:
                        monitor._listeners = []
                        monitor_paused = False
                    return
                self.success = False
                self.shutdown_state = "session_unavailable_unknown"
                self.diagnostic = resolution or "PSU session unavailable; physical output state is UNKNOWN."
                if self.owner is not None:
                    self.owner._psu_shutdown_unverified = not verified_off
                print(f"[PSU] Shutdown not verified: {self.diagnostic}")
                if monitor_paused:
                    monitor._shutdown_in_progress = False
                    monitor.resume_after_self_test()
                    monitor_paused = False
                return
            if psu_lock is None:
                if self.purpose == "exit":
                    self.success = True
                    self.verified_off = False
                    self.shutdown_state = "commands_unavailable_unverified"
                    self.diagnostic = "Shared PSU lock unavailable; OFF commands were not attempted. Physical output state is unknown. Application will close."
                    if self.owner is not None:
                        self.owner._psu_shutdown_unverified = True
                        self.owner._psu_shutdown_verified_off = False
                    print(f"[PSU] {self.diagnostic}")
                    crash_event(
                        "PSU_EXIT_OFF_COMMANDS_UNAVAILABLE", screen=self.active_screen,
                        resource_key="psu", owner=self.owner,
                        reason=self.diagnostic, verified_off=False,
                    )
                    if monitor_paused:
                        monitor._listeners = []
                        monitor_paused = False
                    return
                self.shutdown_state = "session_unavailable_unknown"
                self.diagnostic = "A PSU handle exists but its shared I/O lock is unavailable; output state is unknown."
                if self.owner is not None:
                    self.owner._psu_shutdown_unverified = True
                print(f"[PSU] Shutdown not verified: {self.diagnostic}")
                if monitor_paused:
                    monitor._shutdown_in_progress = False
                    monitor.resume_after_self_test()
                    monitor_paused = False
                return

            monitor_handle = None
            monitor_resource = None
            if monitor is not None:
                try:
                    monitor_session = monitor.registry.get("psu")
                    monitor_handle = getattr(monitor_session, "handle", None)
                    monitor_resource = getattr(monitor_session, "resource_name", None)
                except Exception:
                    pass
            print(
                "[PSU SHUTDOWN] Verified-session context: "
                f"owner_handle_id={id(getattr(self.owner, 'psu_inst', None)) if self.owner else None} "
                f"shutdown_handle_id={id(psu)} resource={getattr(self.owner, 'psu_connection', None)!r} "
                f"identity={getattr(self.owner, 'psu_identity', None)!r} "
                f"resource_manager_id={id(getattr(self.owner, '_psu_shutdown_owned_rm', None)) if self.owner else None} "
                f"monitor_handle_id={id(monitor_handle) if monitor_handle is not None else None} "
                f"monitor_resource={monitor_resource!r}"
            )
            if self.purpose == "disconnect":
                shutdown_stage = "verified_ch3_shutdown"
                shutdown_commands_started = True
                self.success = shutdown_psu_ch3(
                    psu, psu_lock, self.channel_results, owner=self.owner
                )
                self.verified_off = self.success
            else:
                shutdown_stage = "application_exit_channel_off_commands"
                shutdown_commands_started = True
                commands_sent = shutdown_psu_all_channels_best_effort(
                    psu, psu_lock, self.channel_results, owner=self.owner
                )
                self.success = True  # do not gate application exit on VISA writes or session retirement
                # Application close intentionally sends OFF writes only.
                self.verified_off = False
                failed_channels = [
                    f"CH{ch} ({result.get('detail', 'OFF command failed or was not sent')})"
                    for ch, result in self.channel_results.items()
                    if not result.get("write_succeeded", False)
                ]
                self.shutdown_state = "off_commands_sent" if commands_sent else "off_command_write_failed"
                self.diagnostic = (
                    "Channel-specific CH1/CH2/CH3 OFF commands sent; output state was not queried."
                    if commands_sent else
                    "PSU OFF command writes failed for " + "; ".join(failed_channels)
                    + ". Output state was not queried; application will close."
                )
                if self.owner is not None:
                    self.owner._psu_shutdown_unverified = True
                    self.owner._psu_shutdown_verified_off = False
                crash_event(
                    "PSU_EXIT_OFF_COMMANDS_FINISHED", screen=self.active_screen,
                    resource_key="psu", owner=self.owner,
                    all_attempted=all(
                        result.get("command_attempted", False)
                        for result in self.channel_results.values()
                    ), channel_results=self.channel_results,
                    commands_sent=commands_sent, verified_off=False,
                    verification_performed=False, diagnostic=self.diagnostic,
                )
                print(f"[PSU] Application exit: {self.diagnostic}")
                # Do not call VISA close synchronously here: a driver close
                # may block beyond the instrument timeout. Keep the session
                # owned until normal process teardown releases native handles.
                crash_event(
                    "PSU_EXIT_SESSION_RETAINED_FOR_PROCESS_TEARDOWN",
                    screen=self.active_screen, resource_key="psu", owner=self.owner,
                    handle_id=hex(id(psu)), verified_off=False,
                )
            if self.purpose == "disconnect" and not self.success:
                verified = [ch for ch, result in self.channel_results.items()
                            if result["verified_off"]]
                failed = [ch for ch, result in self.channel_results.items()
                          if not result["verified_off"]]
                if verified:
                    self.shutdown_state = "partially_verified"
                    self.diagnostic = (
                        "Partial PSU shutdown: OFF verified for "
                        + ", ".join(f"CH{ch}" for ch in verified)
                        + "; not verified for "
                        + ", ".join(f"CH{ch} ({self.channel_results[ch]['detail']})" for ch in failed)
                        + ". Session retained for retry."
                    )
                else:
                    self.shutdown_state = "shutdown_failed_unverified"
                    self.diagnostic = (
                        "PSU shutdown failed; OFF was not verified for "
                        + ", ".join(f"CH{ch} ({self.channel_results[ch]['detail']})" for ch in failed)
                        + ". Session retained for retry."
                    )
                if self.owner is not None:
                    self.owner._psu_shutdown_unverified = True
            elif self.purpose == "disconnect":
                self.shutdown_state = "shutdown_verified"
                # Close only after consumers stop and every output verifies OFF.
                if self.owner is not None:
                    self.owner._psu_shutdown_unverified = False
                with psu_lock:
                    if self.owner is not None and getattr(self.owner, "psu_inst", None) is not psu:
                        raise RuntimeError("Authoritative PSU session changed before verified shutdown retirement")
                    # Keep the manager alive until its active session has
                    # closed successfully. If close fails, retain both for
                    # the operator's retry attempt.
                    psu.close()
                    crash_event("RESOURCE_HANDLE_CLOSED", screen=self.active_screen,
                                resource_key="psu", handle_type=type(psu).__name__,
                                registry=getattr(self.monitor, "registry", None), owner=self.owner)
                    if self.owner is not None:
                        # Explicit Disconnect only verifies CH3; CH1/CH2 are
                        # intentionally preserved, so it cannot certify that
                        # the complete PSU is safe for an application exit.
                        self.owner._psu_shutdown_verified_off = False
                        publish = getattr(self.owner, "publish_psu_session", None)
                        if callable(publish) and getattr(self.owner, "psu_inst", None) is psu:
                            publish(None, f"verified {self.purpose} PSU shutdown")
                        elif getattr(self.owner, "psu_inst", None) is psu:
                            self.owner.psu_inst = None
                            status = getattr(self.owner, "device_status", None)
                            if isinstance(status, dict):
                                status["PSU (Power Supply)"] = False
                        owned_manager = getattr(self.owner, "_psu_shutdown_owned_rm", None)
                        if owned_manager is not None:
                            owned_manager.close()
                            self.owner._psu_shutdown_owned_rm = None
                            managers = getattr(self.owner, "resource_managers", None)
                            if isinstance(managers, dict) and managers.get("psu") is owned_manager:
                                managers["psu"] = None
                self._clear_monitor_psu_reference()
                if monitor is not None:
                    monitor._listeners = []
                    monitor_paused = False
            if not self.success and monitor_paused:
                # A failed application-exit attempt leaves the app open so the
                # operator can retry. Restore monitoring just as for a failed
                # explicit Disconnect; the PSU session itself remains owned
                # by ConnectionWorker and is not closed here.
                monitor._shutdown_in_progress = False
                monitor.resume_after_self_test()
                monitor_paused = False
            elif monitor_paused and self.purpose == "disconnect":
                monitor._listeners = []
                monitor_paused = False
            elif monitor_paused:
                monitor._listeners = []
                monitor_paused = False
        except Exception as exc:
            print(f"[PSU] Application shutdown failed: {type(exc).__name__}: {exc}")
            crash_event(
                "PSU_SHUTDOWN_FAILED",
                screen=self.active_screen,
                registry=getattr(monitor, "registry", None),
                owner=self.owner,
                purpose=self.purpose,
                failure_stage=shutdown_stage,
                shutdown_commands_started=shutdown_commands_started,
                exception_type=type(exc).__name__,
                exception_message=str(exc),
                traceback=traceback.format_exc(),
                shutdown_handle_id=(
                    hex(id(getattr(self.owner, "psu_inst", None)))
                    if self.owner is not None and getattr(self.owner, "psu_inst", None) is not None
                    else None
                ),
            )
            self.success = False
            self.shutdown_state = "shutdown_failed_unverified"
            self.diagnostic = f"{type(exc).__name__}: {exc}"
            # If shutdown did not complete, retain ownership and leave a
            # recoverable monitor.  Before any PSU command, restore its exact
            # prior shutdown/CH3 policy; after a command may have partially
            # landed, keep CH3 restoration blocked while resuming observation.
            if monitor is not None and self.purpose == "exit":
                try:
                    monitor._shutdown_in_progress = (
                        prior_monitor_shutdown_state if not shutdown_commands_started else False
                    )
                    if not shutdown_commands_started and prior_monitor_ch3_block is not None:
                        monitor._abort_ch3_restore_block = prior_monitor_ch3_block
                    if monitor_paused or getattr(monitor, "_self_test_status_suppressed", False):
                        monitor.resume_after_self_test()
                    monitor_paused = False
                except Exception as resume_exc:
                    print(f"[PSU] Device Monitor resume after failed shutdown failed: {resume_exc}")
            elif monitor_paused and self.purpose == "disconnect":
                try:
                    monitor._shutdown_in_progress = False
                    monitor.resume_after_self_test()
                except Exception as resume_exc:
                    print(f"[PSU] Device Monitor resume after failed Disconnect failed: {resume_exc}")
        finally:
            if ((self.purpose == "exit" and (self.success or self.already_disconnected))
                    or (self.purpose == "disconnect" and self.success)):
                # Listener threads were quiesced above. Retire the centrally
                # owned serial handle only after shutdown/disconnect succeeds.
                try:
                    from core.stm32_commands import STM32RelayController
                    STM32RelayController.close_published_connection(
                        "Application shutdown" if self.purpose == "exit"
                        else "Verified explicit hardware disconnect"
                    )
                except Exception as exc:
                    print(f"[ISTJ] Central connection cleanup failed: {type(exc).__name__}: {exc}")
            # Application exit proceeds after best-effort output commands;
            # this path never represents PSU output-state verification.
            if self.purpose == "exit" and (self.success or self.already_disconnected):
                self._shutdown_apx_for_application_exit()

    def _shutdown_apx_for_application_exit(self):
        """Turn APx generation off and close its session only during app exit."""
        try:
            from devices.apx_analyzer import (
                close_apx, generator_control, get_apx, read_generator_state,
            )
            session = get_apx()
            if session is None:
                self.apx_shutdown_verified = True
                self.apx_shutdown_diagnostic = "No active APx session was available at application shutdown."
                print(f"[APX] {self.apx_shutdown_diagnostic}")
                return

            command_result = generator_control(None, state="off")
            readback = read_generator_state()
            if readback is not False:
                self.apx_shutdown_diagnostic = (
                    "APx generator OFF was not verified; APx session retained "
                    f"(command_return={command_result!r}, readback={readback!r})."
                )
                print(f"[APX] {self.apx_shutdown_diagnostic}")
                return

            print(
                "[APX] Generator OFF verified before application shutdown "
                f"(command_return={command_result!r}, readback={readback!r})"
            )
            if not close_apx():
                from devices.apx_analyzer import _last_apx_close_error
                self.apx_shutdown_diagnostic = (
                    "APx generator OFF was verified, but APx application close failed: "
                    f"{_last_apx_close_error or 'unknown close error'}"
                )
                print(f"[APX] {self.apx_shutdown_diagnostic}")
                return
            if get_apx() is not None:
                self.apx_shutdown_diagnostic = "APx close returned success but its session remains registered."
                print(f"[APX] {self.apx_shutdown_diagnostic}")
                return
            self.apx_shutdown_verified = True
            print("[APX] Application exited and session released during Python application shutdown.")
        except Exception as exc:
            self.apx_shutdown_diagnostic = f"{type(exc).__name__}: {exc}"
            print(f"[APX] Application shutdown cleanup failed: {self.apx_shutdown_diagnostic}")

    def _resolve_psu_session(self):
        """Resolve only the currently published ConnectionWorker PSU session."""
        owner = self.owner
        if owner is None:
            return None, self.psu_lock, (
                "No authoritative ConnectionWorker owner is available; output state is UNKNOWN."
            )

        lock = getattr(owner, "psu_lock", None) or self.psu_lock
        if lock is None:
            return None, None, "The shared PSU I/O lock is unavailable; output state is UNKNOWN."
        try:
            with lock:
                current = getattr(owner, "psu_inst", None)
                if current is None:
                    self.psu = None
                    return None, lock, (
                        "ConnectionWorker has no published PSU session; hardware state is UNKNOWN. "
                        "No competing VISA session was opened."
                    )
                registry = getattr(self.monitor, "registry", None)
                published = None
                if registry is not None:
                    published = registry.get("psu")
                    owner_generation = getattr(owner, "psu_session_generation", None)
                    # ConnectionWorker's handle counter is local to that
                    # worker. InstrumentRegistry generations also advance on
                    # monitor republication/metadata refresh, so comparing
                    # these counters rejects a live shared handle after a few
                    # navigation/recovery cycles. Connected + object identity
                    # is the authoritative ownership check here.
                    if not published.connected or published.handle is not current:
                        crash_event(
                            "PSU_SHUTDOWN_OWNER_REGISTRY_MISMATCH",
                            screen=self.active_screen, registry=registry, owner=owner,
                            operation="resolve_connection_worker_psu_session",
                            mismatch_reason=(
                                "registry disconnected" if not published.connected
                                else "registry handle differs from ConnectionWorker handle"
                            ),
                            owner_handle_id=hex(id(current)),
                            owner_generation=owner_generation,
                            registry_generation=published.generation,
                            registry_handle_id=(hex(id(published.handle))
                                                if published.handle is not None else None),
                            registry_connected=published.connected,
                        )
                        self.psu = None
                        return None, lock, (
                            "ConnectionWorker and Device Monitor disagree about the PSU session; "
                            "hardware state is UNKNOWN. No PSU command was issued."
                        )
                self.psu = current
                print(
                    f"[PSU SHUTDOWN] Reusing published PSU session: "
                    f"resource={(published.resource_name if published is not None else getattr(owner, 'psu_connection', None))!r} "
                    f"handle_id={id(current)} "
                    f"lock_id={id(lock)} identity={getattr(owner, 'psu_identity', None)!r}"
                )
                return current, lock, ""
        except Exception as exc:
            diagnostic = f"Could not resolve the published PSU session: {type(exc).__name__}: {exc}; output state is UNKNOWN."
            print(f"[PSU] {diagnostic}")
            crash_event(
                "PSU_SHUTDOWN_SESSION_RESOLUTION_FAILED",
                screen=self.active_screen,
                registry=getattr(self.monitor, "registry", None),
                owner=owner,
                operation="resolve_connection_worker_psu_session",
                handle_id=hex(id(current)) if "current" in locals() and current is not None else None,
                exception_type=type(exc).__name__,
                exception_message=str(exc),
                traceback=traceback.format_exc(),
            )
            return None, lock, diagnostic

    @staticmethod
    def _close_stale_handle(handle, lock):
        """Release an invalid handle only after shutdown coordination owns its lock."""
        if handle is None or lock is None:
            return
        try:
            with lock:
                handle.close()
        except Exception as exc:
            print(f"[PSU] Stale handle release failed: {type(exc).__name__}: {exc}")

    def _publish_owner_session(self, handle, lock, source):
        if self.owner is None:
            return
        try:
            if lock is not None:
                with lock:
                    publish = getattr(self.owner, "publish_psu_session", None)
                    if callable(publish):
                        publish(handle, source)
                    else:
                        self.owner.psu_inst = handle
                        status = getattr(self.owner, "device_status", None)
                        if isinstance(status, dict):
                            status["PSU (Power Supply)"] = handle is not None
            else:
                self.owner.psu_inst = handle
        except Exception as exc:
            print(f"[PSU] Could not publish owner session state: {exc}")

    def _clear_monitor_psu_reference(self):
        monitor = self.monitor
        if monitor is None:
            return
        try:
            current = monitor.registry.get("psu")
            closed_manager = getattr(current, "resource_manager", None)
            monitor.registry.mark_disconnected(
                "psu", "PSU shutdown completed or no session remained",
                clear_handle=True, clear_resource_manager=True,
            )
            if getattr(monitor, "_worker", None) is not None:
                monitor._worker.psu_inst = None
                status = getattr(monitor._worker, "device_status", None)
                if isinstance(status, dict):
                    status["PSU (Power Supply)"] = False
                managers = getattr(monitor._worker, "resource_managers", None)
                if isinstance(managers, dict) and managers.get("psu") is closed_manager:
                    managers["psu"] = None
        except Exception as exc:
            print(f"[PSU] Could not clear Device Monitor PSU reference: {exc}")


# ============================================================================
# APPLICATION
# ============================================================================

class HALApplication(QApplication):
    def __init__(self):
        super().__init__(sys.argv)
        from devices.instrument_registry import InstrumentRegistry
        from core.stm32_commands import STM32RelayController
        self.instrument_registry = InstrumentRegistry()
        from devices.apx_analyzer import APX_SESSION_OWNER
        APX_SESSION_OWNER.bind_registry(self.instrument_registry)
        STM32RelayController.register_session_registry(self.instrument_registry)
        self.main_window = None
        self.current_screen = None
        self._navigation_in_progress = False
        self._navigation_screens = weakref.WeakSet()
        self.device_status = {}
        self._psu_owner = None
        self._psu_shutdown_done = False
        self._visited_test_mode = False   # set True by Single/Full Test; consumed once by show_equipment_self_check()

        # ✅ Screen cache — reuse instead of recreate
        self._test_selection_screen = None
        self._connection_screen = None
        self._active_monitor = None   # ← persistent DeviceMonitor, survives navigation

        self._shutdown_in_progress = False
        self._application_exit_requested = False
        self._shutdown_thread = None
        self._shutdown_target = None
        self._shutdown_diagnostic = ""
        self._shutdown_action = "exit"
        self._shutdown_callback = None
        self._test_screens = weakref.WeakSet()
        self.setQuitOnLastWindowClosed(False)
        self.installEventFilter(self)
        self.aboutToQuit.connect(self._on_quit)

    def _get_psu_owner(self, screen=None):
        # The connection screen may replace its worker during a retry. Always
        # prefer that live worker over the cached owner from the prior run.
        connection = self.__dict__.get("_connection_screen")
        owner = getattr(connection, "worker", None)
        if owner is None:
            monitor = self.__dict__.get("_active_monitor")
            owner = getattr(monitor, "_worker", None) if monitor is not None else None
        if owner is None and screen is not None:
            owner = (getattr(screen, "psu_owner", None)
                     or getattr(screen, "connection_worker", None))
        if owner is None:
            owner = self.__dict__.get("_psu_owner")
        if owner is not None:
            self._psu_owner = owner
        return owner

    def _trigger_psu_shutdown(self, existing_psu=None, psu_lock=None):
        if self._psu_shutdown_done:
            return True
        if self._shutdown_in_progress:
            return False
        screen = getattr(self, "current_screen", None)
        owner = self._get_psu_owner(screen)
        if owner is None and (existing_psu is not None or psu_lock is not None):
            owner = SimpleNamespace(psu_inst=existing_psu, psu_lock=psu_lock)

        monitor = getattr(self, "_active_monitor", None)
        if monitor is not None:
            monitor._shutdown_in_progress = True
            if QThread.currentThread() == monitor.thread():
                monitor._reconnect_timer.stop()
        self._shutdown_in_progress = True
        refresh = getattr(self, "_self_test_refresh_thread", None)
        self._shutdown_thread = PSUShutdownThread(
            getattr(owner, "psu_inst", None),
            psu_lock or getattr(owner, "psu_lock", None),
            monitor, screen, owner,
            coordinator_workers=(refresh,) if refresh is not None else (),
            purpose=self.__dict__.get("_shutdown_action", "exit"),
        )
        track_worker(self._shutdown_thread,
                     label=f"PSUShutdown:{self.__dict__.get('_shutdown_action', 'exit')}",
                     screen=screen, registry=getattr(monitor, "registry", _diagnostic_attr(self, "instrument_registry")),
                     owner=owner)
        self._shutdown_thread.finished.connect(self._on_psu_shutdown_thread_finished)
        self._shutdown_thread.start()
        return True

    def _request_psu_disconnect(self, screen, callback):
        """Run the same owner based PSU coordinator for an explicit Disconnect."""
        if self._shutdown_in_progress:
            return False
        self._shutdown_action = "disconnect"
        crash_event("DEVICE_DISCONNECT_STARTED", screen=screen,
                    registry=_diagnostic_attr(self, "instrument_registry"),
                    owner=_diagnostic_psu_owner(self, screen))
        self._shutdown_callback = callback
        self._shutdown_target = None
        self._begin_psu_shutdown_for_active_screen(screen=screen)
        return True

    def _begin_psu_shutdown_for_active_screen(self, screen=None):
        if screen is None:
            screen = getattr(self, "current_screen", None)
        if screen is not None:
            try:
                screen._psu_shutdown_in_progress = True
                screen._disconnect_in_progress = True
                screen._reconnect_generation = getattr(screen, "_reconnect_generation", 0) + 1
                for name in ("abort_event", "operator_event", "_operator_event", "_psu_ready_event", "_abort_pending_event", "_reconnect_event"):
                    event = getattr(screen, name, None)
                    if event is not None:
                        event.set()
                cancel = getattr(screen, "_cancel_inspection_pause", None)
                if callable(cancel):
                    cancel()
            except Exception as exc:
                if self.__dict__.get("_shutdown_action", "exit") == "disconnect":
                    self._finish_psu_shutdown_request(False, str(exc), False)
                else:
                    self._on_psu_shutdown_completed(False, str(exc))
                return
        monitor = getattr(self, "_active_monitor", None)
        if monitor is not None:
            monitor._shutdown_in_progress = True
            monitor._reconnect_timer.stop()
        self._trigger_psu_shutdown()

    def _on_psu_shutdown_thread_finished(self):
        thread = self._shutdown_thread
        if thread is None:
            self._on_psu_shutdown_completed(False, "Shutdown worker reference was lost.")
            return
        self._on_psu_shutdown_completed(thread.success, thread.diagnostic)

    def register_test_screen(self, screen):
        """Retain test screens for lifecycle diagnostics; close checks use current_screen."""
        screens = self.__dict__.setdefault("_test_screens", weakref.WeakSet())
        try:
            screens.add(screen)
        except TypeError:
            # Qt wrappers are weak-referenceable in supported PyQt versions;
            # keep a small fallback for test doubles and alternate bindings.
            screens = self.__dict__.setdefault("_test_screen_refs", [])
            if screen not in screens:
                screens.append(screen)

    @staticmethod
    def _thread_is_running(thread):
        if thread is None:
            return False
        try:
            return bool(thread.isRunning())
        except (AttributeError, RuntimeError):
            return False

    def _active_test_screen(self):
        # Only the screen currently presented by the application can own this
        # close restriction. A hidden screen retained for navigation, or an
        # old worker object, must not block closing from another screen.
        screen = self.__dict__.get("current_screen")
        if screen is None:
            return None

        screen_types = {
            ("screens.single_test_interface", "SingleTestScreen"),
            ("screens.full_test_screen", "FullTestScreen"),
        }
        if not any((base.__module__, base.__name__) in screen_types
                   for base in type(screen).__mro__):
            return None

        if getattr(screen, "_test_lifecycle_active", False):
            return screen

        # Keep close blocked through startup, paused/operator waits, normal
        # completion cleanup and abort/report cleanup. These checks apply only
        # to current_screen, so dead workers or hidden screens cannot retain
        # close-blocking ownership after navigation.
        worker_names = (
            "_startup_preparation_thread", "init_thread", "psu_thread",
            "_completion_cleanup_thread", "_abort_wait_thread", "_abort_worker",
            "_abort_report_thread", "_abort_recovery_thread",
            "_disconnect_cleanup_thread",
        )
        if any(self._thread_is_running(getattr(screen, name, None))
               for name in worker_names):
            return screen
        if (getattr(screen, "_abort_request_in_progress", False)
                or getattr(screen, "_abort_confirmation_open", False)
                or getattr(screen, "_user_abort_cleanup_active", False)):
            return screen
        return None

    def _reject_close_for_active_test(self):
        screen = self._active_test_screen()
        if screen is None:
            return False
        QMessageBox.warning(
            screen, "Test Running",
            "A test is currently running. Complete or abort the test to close the application.",
            QMessageBox.Ok,
        )
        return True

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.Show and isinstance(watched, QMainWindow)
                and watched is not self.main_window):
            # Observe screens for explicit transition cleanup, but never infer
            # navigation ownership from an arbitrary Show event. Only
            # _navigate_screen() may update current_screen.
            try:
                self.__dict__.setdefault("_navigation_screens", weakref.WeakSet()).add(watched)
            except (AttributeError, TypeError):
                pass
            return False
        if event.type() == QEvent.Close and watched is self.main_window:
            if self._psu_shutdown_done:
                return False
            event.ignore()
            if self.__dict__.get("_application_exit_requested", False):
                return True
            if self._reject_close_for_active_test():
                return True
            if not self._shutdown_in_progress:
                self._shutdown_target = watched
                self._application_exit_requested = True
                self._begin_application_shutdown()
            return True
        navigation_screens = self.__dict__.get("_navigation_screens", ())
        try:
            is_registered_screen = watched in navigation_screens
        except (RuntimeError, TypeError):
            is_registered_screen = False
        if (event.type() == QEvent.Close
                and (watched is self.current_screen or is_registered_screen)
                and event.spontaneous()):
            # A window-manager close is an application-exit request. Calls to
            # close() made by navigation and screen cleanup are programmatic
            # and must remain local to that screen. Registered top-level
            # windows include the Equipment Self Test's separate Reports
            # window; closing that window must still run application cleanup.
            if self._psu_shutdown_done:
                return False
            event.ignore()
            if self.__dict__.get("_application_exit_requested", False):
                return True
            if self._reject_close_for_active_test():
                return True
            if not self._shutdown_in_progress:
                self._shutdown_target = watched
                self._application_exit_requested = True
                self._begin_application_shutdown()
            return True
        return super().eventFilter(watched, event)

    def _begin_application_shutdown(self):
        if self._reject_close_for_active_test():
            return False
        self._application_exit_requested = True
        self._shutdown_action = "exit"
        current_screen = _diagnostic_attr(self, "current_screen")
        crash_event("APPLICATION_SHUTDOWN_STARTED", screen=current_screen,
                    registry=_diagnostic_attr(self, "instrument_registry"),
                    owner=_diagnostic_psu_owner(self, current_screen))
        self._shutdown_callback = None
        self._begin_psu_shutdown_for_active_screen()

    def _on_psu_shutdown_completed(self, success, diagnostic):
        self._shutdown_in_progress = False
        self._shutdown_diagnostic = diagnostic or ""
        thread = getattr(self, "_shutdown_thread", None)
        already_disconnected = bool(getattr(thread, "already_disconnected", False))
        crash_event("DEVICE_DISCONNECT_COMPLETED" if self.__dict__.get("_shutdown_action") == "disconnect"
                    else "APPLICATION_SHUTDOWN_CLEANUP_COMPLETED",
                    screen=_diagnostic_attr(self, "current_screen"),
                    registry=_diagnostic_attr(self, "instrument_registry"),
                    owner=_diagnostic_psu_owner(self, _diagnostic_attr(self, "current_screen")),
                    result="success" if success else "failed",
                    verified_off=getattr(thread, "verified_off", None))
        if self.__dict__.get("_shutdown_action", "exit") == "disconnect":
            self._finish_psu_shutdown_request(success, diagnostic, already_disconnected)
            return
        if not success:
            print(f"[PSU] Application exit coordination failed: {self._shutdown_diagnostic}")
            crash_event(
                "APPLICATION_EXIT_CONTINUING_AFTER_PSU_COORDINATION_FAILURE",
                screen=_diagnostic_attr(self, "current_screen"),
                registry=_diagnostic_attr(self, "instrument_registry"),
                owner=_diagnostic_psu_owner(self, _diagnostic_attr(self, "current_screen")),
                diagnostic=self._shutdown_diagnostic,
                verified_off=getattr(getattr(self, "_shutdown_thread", None), "verified_off", False),
            )
            # Application-exit PSU cleanup is best-effort only. Keep the
            # physical state explicitly unverified and allow the close flow
            # to complete; operator-driven disconnect and test cleanup keep
            # their separate verified failure dialogs.
        elif already_disconnected:
            print(f"[PSU] Application exit: {self._shutdown_diagnostic}")
        elif diagnostic:
            print(f"[PSU] Application exit: {diagnostic}")
        self._application_exit_requested = True
        self._psu_shutdown_done = True
        target = self._shutdown_target
        self._shutdown_target = None
        if target is not None:
            try:
                target._safe_to_close = True
            except Exception:
                pass
            target.close()
        QApplication.quit()

    def _finish_psu_shutdown_request(self, success, diagnostic, already_disconnected):
        self._shutdown_in_progress = False
        callback = self._shutdown_callback
        self._shutdown_callback = None
        self._shutdown_action = "exit"
        if callback is not None:
            callback(bool(success), diagnostic or "", bool(already_disconnected))

    def quit(self):
        """Route explicit Python-level quit calls through asynchronous cleanup."""
        if self._reject_close_for_active_test():
            return None
        if self._psu_shutdown_done:
            return QApplication.quit()
        self._application_exit_requested = True
        if not self._shutdown_in_progress:
            self._shutdown_target = None
            self._begin_application_shutdown()
        return None

    def _on_quit(self):
        current_screen = _diagnostic_attr(self, "current_screen")
        crash_event("APPLICATION_ABOUT_TO_QUIT", screen=current_screen,
                    registry=_diagnostic_attr(self, "instrument_registry"),
                    owner=_diagnostic_psu_owner(self, current_screen),
                    shutdown_done=bool(self._psu_shutdown_done))
        if not self._psu_shutdown_done:
            print("[PSU] ERROR: QApplication quit bypassed the shutdown coordinator.")

    def _reset_psu_shutdown_guard(self):
        self._psu_shutdown_done = False

    def _reset_visited_test_mode(self):
        self._visited_test_mode = False

    def _navigate_screen(self, source, destination):
        """Perform one explicit top-level screen transition.

        The source and destination are supplied by the signal owner. Previously
        shown windows are hidden as a safeguard against stale nested windows
        remaining visible after a parent transition.
        """
        state = self.__dict__
        if (state.get("_application_exit_requested", False)
                or not is_live_widget(destination)
                or state.get("_navigation_in_progress", False)):
            return False
        current = state.get("current_screen")
        if current is not None and not is_live_widget(current):
            state["current_screen"] = None
            current = None
        if source is not None and not is_live_widget(source):
            return False
        if source is not None and current is not None and source is not current:
            return False

        state["_navigation_in_progress"] = True
        crash_event("SCREEN_TRANSITION_STARTED", screen=source,
                    from_screen=type(source).__name__ if source is not None else None,
                    to_screen=type(destination).__name__ if destination is not None else None,
                    registry=state.get("instrument_registry"))
        nav_started = getattr(source, "_nav_started_at", None)

        def nav_diagnostic(message):
            if nav_started is not None:
                elapsed = (time.perf_counter() - nav_started) * 1000.0
                print(f"[NAV] {message}; elapsed_ms={elapsed:.1f}")

        try:
            windows = []
            candidates = list(state.get("_navigation_screens", ()))
            candidates.extend(
                window for window in QApplication.topLevelWidgets()
                if isinstance(window, QMainWindow) and window is not state.get("main_window")
            )
            candidates.extend((source, destination))
            for candidate in candidates:
                if candidate is not None and not any(candidate is existing for existing in windows):
                    windows.append(candidate)

            # Build and paint the destination before hiding the current
            # screen, so the operator never sees an empty desktop during a
            # cached-screen transition.
            if hasattr(destination, "setUpdatesEnabled"):
                destination.setUpdatesEnabled(True)
            if hasattr(destination, "ensurePolished"):
                destination.ensurePolished()
            layout = destination.layout() if hasattr(destination, "layout") else None
            if layout is not None:
                layout.activate()
            state["current_screen"] = destination
            # Preserve the destination's existing window state. Showing a
            # hidden maximized window as normal and relying on its cached
            # native geometry can leave the client area at its old size.
            if (getattr(destination, "_maximize_on_navigation", False) is True
                    or getattr(destination, "isMaximized", lambda: False)() is True):
                destination.showMaximized()
            else:
                destination.show()
            if hasattr(destination, "raise_"):
                destination.raise_()
            if hasattr(destination, "activateWindow"):
                destination.activateWindow()
            if type(destination).__name__ == "TestSelectionScreen":
                nav_diagnostic("Test Selection shown")
            if hasattr(destination, "repaint"):
                destination.repaint()
            if type(destination).__name__ == "TestSelectionScreen":
                nav_diagnostic("Test Selection first paint completed")

            for window in windows:
                if window is destination:
                    continue
                try:
                    if window.isVisible():
                        window.hide()
                except (AttributeError, RuntimeError):
                    continue

            if type(destination).__name__ == "TestSelectionScreen":
                nav_diagnostic("Equipment Self Test hidden")
            crash_event("SCREEN_TRANSITION_COMPLETED", screen=destination,
                        from_screen=type(source).__name__ if source is not None else None,
                        to_screen=type(destination).__name__ if destination is not None else None,
                        registry=state.get("instrument_registry"))
            return True
        except Exception as exc:
            # Do not leave the active-screen pointer on a destination that
            # could not be shown or painted.
            state["current_screen"] = source if is_live_widget(source) else current
            try:
                if destination is not source:
                    destination.hide()
            except Exception:
                pass
            if is_live_widget(source):
                try:
                    source.show()
                    source.raise_()
                    source.activateWindow()
                except Exception:
                    pass
            print(f"[NAV] Transition failed; retained the previous screen: {exc}")
            crash_event("SCREEN_TRANSITION_FAILED", screen=source,
                        to_screen=type(destination).__name__ if destination is not None else None,
                        exception_type=type(exc).__name__)
            return False
        finally:
            state["_navigation_in_progress"] = False

    def _hide_current(self):
        """Compatibility helper; explicit transitions should use _navigate_screen."""
        screen = getattr(self, "current_screen", None)
        if screen is not None:
            screen.hide()

    # ── Login ─────────────────────────────────────────────────────────────────
    def show_login(self):
        if self.__dict__.get("_application_exit_requested", False):
            return False
        self.logged_in_name = None
        self.logged_in_emp_id = None
        self.device_status = {}
        self._reset_psu_shutdown_guard()
        self._reset_visited_test_mode()

        # ✅ Clear cached screens on logout — fresh session
        self._test_selection_screen = None
        self._connection_screen = None
        self._active_monitor = None

        if self.main_window is None:
            self.main_window = QMainWindow()
            self.main_window.setGeometry(100, 100, 550, 550)
            self.main_window.setWindowTitle("HAL")
            self.main_window.setWindowIcon(QIcon(str(RESOURCES_DIR / "istj.png")))
            self.main_window.setFixedSize(550, 550)
            self.main_window.setStyleSheet("background: linear-gradient(to bottom, #e0f7fa, #ffffff);")

        login_screen = LoginScreen()
        login_screen.login_success.connect(self.on_login_success)
        HALApplication._navigate_screen(self, getattr(self, "current_screen", None), login_screen)

    # ── Login success ─────────────────────────────────────────────────────────
    def on_login_success(self, name, emp_id): #, real_designation
        self.logged_in_name = name
        self.logged_in_emp_id = emp_id

        try:
            self.show_connection(name, emp_id)
        except Exception as e:
            QMessageBox.critical(None, "Critical Error", str(e))

    # ── Connection screen ─────────────────────────────────────────────────────
    def show_connection(self, name, emp_id, source_screen=None):
        if self.__dict__.get("_application_exit_requested", False):
            return False
        source = source_screen if source_screen is not None else getattr(self, "current_screen", None)
        # ✅ Reuse cached connection screen if it exists
        if not is_live_widget(self._connection_screen):
            self._connection_screen = ConnectionScreen(
                name, emp_id, instrument_registry=getattr(self, "instrument_registry", None),
            )
            self._connection_screen.test_selection_requested.connect(self.on_connection_complete)
            self._connection_screen.logout_requested.connect(self.show_login)
            crash_event("SCREEN_CREATED", screen=self._connection_screen,
                        screen_kind="ConnectionScreen",
                        registry=_diagnostic_attr(self, "instrument_registry"))
        if source_screen is not None:
            crash_event("DEVICE_RECONNECT_STARTED", screen=source_screen,
                        registry=_diagnostic_attr(self, "instrument_registry"),
                        owner=getattr(self._connection_screen, "worker", None))

        if getattr(self._connection_screen, "worker", None) is not None:
            self._psu_owner = self._connection_screen.worker
        HALApplication._navigate_screen(self, source, self._connection_screen)

    # ── Connection complete ───────────────────────────────────────────────────
    def on_connection_complete(self):
        if self.__dict__.get("_application_exit_requested", False):
            return False
        if self.current_screen:
            self.device_status = getattr(self.current_screen, "device_status", {})
        connection = getattr(self, "_connection_screen", None)
        owner = getattr(connection, "worker", None)
        if owner is not None:
            self._psu_owner = owner
        crash_event("DEVICE_RECONNECT_COMPLETED", screen=self.current_screen,
                    registry=_diagnostic_attr(self, "instrument_registry"), owner=owner)

        self._reset_psu_shutdown_guard()
        self._reset_visited_test_mode()
        self.show_test_selection(source_screen=getattr(self, "_connection_screen", None))

    # ── Test selection ────────────────────────────────────────────────────────
    def show_test_selection(self, source_screen=None):
        if self.__dict__.get("_application_exit_requested", False):
            return False
        source = source_screen if source_screen is not None else getattr(self, "current_screen", None)
        # ✅ Reuse cached test selection screen if it exists
        if not is_live_widget(self._test_selection_screen):
            self._test_selection_screen = TestSelectionScreen()
            selection = self._test_selection_screen
            selection.full_test_requested.connect(lambda: self.show_full_test(source_screen=selection))
            selection.unit_test_requested.connect(lambda: self.show_unit_test(source_screen=selection))
            selection.equipment_self_test_requested.connect(
                lambda: self.show_equipment_self_check(source_screen=selection)
            )
            selection.test_reports_requested.connect(lambda: self.show_test_reports(source_screen=selection))
            selection.return_to_connection.connect(
                lambda: self.on_disconnect_return(source_screen=selection)
            )

        # Use the existing connection owners during the Disconnect workflow.
        self._test_selection_screen.connection_worker = getattr(
            self._connection_screen, "worker", None
        )
        self._test_selection_screen.device_monitor = self._active_monitor
        self._test_selection_screen.instrument_registry = self.__dict__.get("instrument_registry")
        # DeviceMonitor is started only on Equipment Self Test entry. The
        # ConnectionWorker publishes its connected sessions directly to the
        # shared registry, so opening Test Selection never starts listeners.
        return HALApplication._navigate_screen(self, source, self._test_selection_screen)

    # ── Full test ─────────────────────────────────────────────────────────────
    def show_full_test(self, source_screen=None):
        if self.__dict__.get("_application_exit_requested", False):
            return False
        source = source_screen if source_screen is not None else getattr(self, "current_screen", None)
        # Back/Abort shut PSU CH3 off, so Equipment Self Check must run the
        # scan (CH3 on + ISTJ discovery) instead of the fast path.
        self._visited_test_mode = False
        # Full test screen is heavy/stateful — always create fresh
        full_test_screen = FullTestScreen(
            psu_owner=getattr(self._connection_screen, "worker", None),
            instrument_registry=self.__dict__.get("instrument_registry"),
        )
        crash_event("SCREEN_CREATED", screen=full_test_screen, screen_kind="FullTestScreen",
                    registry=_diagnostic_attr(self, "instrument_registry"),
                    owner=getattr(self._connection_screen, "worker", None))
        full_test_screen.return_to_test_selection.connect(
            lambda screen=full_test_screen: self.on_full_test_return(screen)
        )
        full_test_screen.return_to_connection.connect(
            lambda screen=full_test_screen: self.on_disconnect_return(screen)
        )
        self._full_test_screen = full_test_screen
        HALApplication._navigate_screen(self, source, full_test_screen)

    def on_full_test_return(self, source_screen=None):
        if self.__dict__.get("_application_exit_requested", False):
            return False
        source = source_screen if source_screen is not None else getattr(self, "_full_test_screen", None)
        if source is not None and getattr(self, "current_screen", None) is not source:
            return
        self.show_test_selection(source_screen=source)

    # ── Disconnect / return ───────────────────────────────────────────────────
    def on_disconnect_return(self, source_screen=None):
        if self.__dict__.get("_application_exit_requested", False):
            return False
        if self.__dict__.get("_disconnect_return_pending", False):
            return False
        source = source_screen if source_screen is not None else getattr(self, "current_screen", None)
        if getattr(source, "_startup_precheck_failure_return", False):
            # Single/Full Test do not run DeviceMonitor listeners. Their own
            # cleanup is complete before this signal, so return immediately.
            source._startup_precheck_failure_return = False
            HALApplication._finish_precheck_failure_return(self, source)
            return
        monitor = self._active_monitor
        if monitor is not None:
            # Do not expose a new ConnectionWorker while old reconnect/removal
            # jobs still own instrument sessions. DeviceMonitor completes
            # shutdown asynchronously and retains those owners until finished.
            self._disconnect_return_pending = True
            self._disconnect_return_source = source
            slot = lambda ok, diagnostic, m=monitor: HALApplication._on_disconnect_monitor_stopped(
                self, m, ok, diagnostic,
            )
            self._disconnect_monitor_shutdown_slot = slot
            shutdown_signal = getattr(monitor, "shutdown_completed", None)
            if shutdown_signal is not None:
                shutdown_signal.connect(slot, Qt.QueuedConnection)
            monitor.stop_all()
            if shutdown_signal is not None and getattr(monitor, "shutdown_pending", False):
                return
            # stop_all can finish synchronously when no workers/listeners exist.
            HALApplication._on_disconnect_monitor_stopped(self, monitor, True, "")
            return
        HALApplication._finish_disconnect_return(self, source)

    def _finish_precheck_failure_return(self, source):
        self.show_connection(self.logged_in_name, self.logged_in_emp_id, source_screen=source)
        connection = getattr(self, "_connection_screen", None)
        clear_logs = getattr(connection, "clear_connection_logs", None)
        if callable(clear_logs):
            clear_logs()

    def _on_disconnect_monitor_stopped(self, monitor, success, diagnostic):
        if monitor is not self._active_monitor or not getattr(self, "_disconnect_return_pending", False):
            return
        slot = getattr(self, "_disconnect_monitor_shutdown_slot", None)
        shutdown_signal = getattr(monitor, "shutdown_completed", None)
        if slot is not None and shutdown_signal is not None:
            try:
                shutdown_signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._disconnect_monitor_shutdown_slot = None
        if not success:
            print(f"[NAV] Device Monitor shutdown is unresolved: {diagnostic}", flush=True)
            return
        worker = getattr(monitor, "_worker", None)
        if worker is not None:
            worker.psu_inst = None
            status = getattr(worker, "device_status", None)
            if isinstance(status, dict):
                status["PSU (Power Supply)"] = False
                status["Microcontroller"] = False
        for key in ("psu", "istj"):
            monitor.registry.mark_disconnected(
                key, "Operator returned to the connection screen", clear_handle=True,
            )
        crash_event("DEVICE_DISCONNECT_COMPLETED", screen=getattr(self, "_disconnect_return_source", None),
                    registry=_diagnostic_attr(self, "instrument_registry", getattr(monitor, "registry", None)),
                    owner=worker)
        self._active_monitor = None
        source = getattr(self, "_disconnect_return_source", None)
        HALApplication._finish_disconnect_return(self, source)

    def _finish_disconnect_return(self, source):
        self._disconnect_return_pending = False
        self._disconnect_return_source = None
        # ✅ Invalidate cached connection screen — need fresh one after disconnect
        self._connection_screen = None
        self._test_selection_screen = None
        self.show_connection(self.logged_in_name, self.logged_in_emp_id, source_screen=source)

    # ── Equipment self check ──────────────────────────────────────────────────

    def show_equipment_self_check(self, source_screen=None):
        if self.__dict__.get("_application_exit_requested", False):
            return False
        # BEFORE: _hide_current() + processEvents() ran FIRST, so the previous
        #         screen disappeared while Equipment Self Check was still
        #         being built/blocking, exposing a blank window.
        # AFTER:  remember the previous screen and keep it VISIBLE until the
        #         new screen is fully constructed and painted.
        prev_screen = source_screen if source_screen is not None else getattr(self, "current_screen", None)

        worker = getattr(self._connection_screen, "worker", None)
        monitor = self._active_monitor
        start_monitor_after_navigation = False

        if monitor is None and worker is not None:
            from devices.device_monitor import DeviceMonitor
            registry = self.__dict__.get("instrument_registry")
            if registry is None:
                from devices.instrument_registry import InstrumentRegistry
                registry = InstrumentRegistry()
                self.__dict__["instrument_registry"] = registry
            monitor = DeviceMonitor(registry=registry)
            start_monitor_after_navigation = True
            self._active_monitor = monitor

        came_from_test_screen = self._visited_test_mode
        self._visited_test_mode = False

        initial_status = dict(worker.device_status) if worker is not None else dict(self.device_status)
        monitor_registry = getattr(monitor, "registry", None) if monitor is not None else None
        if monitor_registry is not None and worker is not None and not start_monitor_after_navigation:
            # Paint from the current authoritative session snapshot. This is
            # read-only and performs no discovery or instrument I/O.
            status_by_key = {
                "PSU (Power Supply)": "psu", "Audio Analyzer": "audio_analyzer",
                "Microcontroller": "istj", "DMM (Digital Multimeter)": "dmm",
                "Oscilloscope": "oscilloscope",
            }
            for ui_name, key in status_by_key.items():
                session = monitor_registry.get(key)
                connected = bool(session.connected and session.handle is not None)
                if key == "audio_analyzer" and connected:
                    from devices.apx_analyzer import APX_SESSION_OWNER
                    apx_owner = APX_SESSION_OWNER.snapshot()
                    connected = bool(apx_owner.valid and apx_owner.handle is session.handle)
                if key == "istj" and connected:
                    connected = bool(getattr(session.handle, "is_open", False))
                initial_status[ui_name] = connected
        self.device_status = initial_status

        # AFTER: build the screen without showing it. If construction fails,
        #        keep the working previous screen visible and report it.
        try:
            equipment_screen = EquipmentSelfCheckScreen(
                device_status=initial_status,
                monitor=monitor,
            )
        except Exception as e:
            traceback.print_exc()
            print(f"[NAV] Equipment Self Check construction failed: {e}")
            try:
                QMessageBox.warning(
                    prev_screen, "Equipment Self Check",
                    f"Could not open Equipment Self Check:\n\n{e}",
                )
            except Exception:
                pass
            if monitor is not None:
                monitor.resume_after_self_test()
            return   # prev_screen was never hidden

        crash_event("SCREEN_CREATED", screen=equipment_screen,
                    screen_kind="EquipmentSelfCheckScreen", registry=monitor_registry, owner=worker)

        equipment_screen.return_to_test_selection.connect(
            lambda screen=equipment_screen: self._on_equipment_self_check_return(screen)
        )

        if monitor is not None:
            # Disconnect only the previous Equipment Self Check screen's
            # slots; other monitor subscribers remain intact.
            previous_binding = self.__dict__.get("_equipment_monitor_binding")
            if previous_binding is not None:
                previous_monitor, previous_screen, disconnected_slot, reconnected_slot = previous_binding
                try:
                    previous_monitor.device_disconnected.disconnect(disconnected_slot)
                except (TypeError, RuntimeError):
                    pass
                try:
                    previous_monitor.device_reconnected.disconnect(reconnected_slot)
                except (TypeError, RuntimeError):
                    pass
            def disconnected_slot(name, message, s=equipment_screen):
                if self.current_screen is not s:
                    return
                try:
                    if s.isVisible():
                        s.on_device_disconnected(name, message)
                except RuntimeError:
                    pass

            def reconnected_slot(name, s=equipment_screen):
                if self.current_screen is not s:
                    return
                try:
                    if s.isVisible():
                        s.on_device_reconnected(name)
                except RuntimeError:
                    pass
            monitor.device_disconnected.connect(disconnected_slot, Qt.QueuedConnection)
            monitor.device_reconnected.connect(reconnected_slot, Qt.QueuedConnection)
            self._equipment_monitor_binding = (
                monitor, equipment_screen, disconnected_slot, reconnected_slot,
            )
            equipment_screen._monitor = monitor

        # AFTER: the screen is fully built -> show it, let Qt run one
        #        layout/paint pass, and only THEN hide the previous screen.
        if not HALApplication._navigate_screen(self, prev_screen, equipment_screen):
            if monitor is not None:
                try:
                    monitor._reconnect_timer.stop()
                    monitor.resume_after_self_test()
                except Exception:
                    pass
            return
        equipment_screen.showMaximized()
        if monitor is not None and hasattr(monitor, "start_windows_device_notifications"):
            # Device arrivals/removals are reported by Windows when possible;
            # DeviceMonitor retains its short polling fallback on every OS.
            monitor.start_windows_device_notifications(self)

        # Start Device Monitor only after the Equipment Self Check screen is
        # visible. Its existing listeners/recovery can inspect hardware, but
        # that work is post-navigation and never gates opening the screen.
        if start_monitor_after_navigation:
            monitor.start_all(worker)
        elif monitor is not None and worker is not None:
            # Existing monitors may have been quiesced while navigating away.
            # Rebind listeners from the registry and restart polling only.
            monitor.resume_equipment_monitoring(worker)

    def _on_equipment_self_check_return(self, source_screen):
        """Restore cached Test Selection first, then quiesce hardware in background."""
        if self.__dict__.get("_application_exit_requested", False):
            return
        if getattr(self, "current_screen", None) is not source_screen:
            return
        selection = getattr(self, "_test_selection_screen", None)
        if selection is None:
            # Equipment Self Check is only reachable from Test Selection, but
            # preserve a safe fallback if an older route omitted the cache.
            self.show_test_selection(source_screen=source_screen)
            selection = self._test_selection_screen
        if selection is None:
            return
        try:
            selection.set_hardware_coordination_locked(True)
        except Exception as exc:
            print(f"[NAV] Could not lock Test Selection hardware controls: {exc}")
        navigated = False
        try:
            navigated = bool(self.show_test_selection(source_screen=source_screen))
        except Exception as exc:
            print(f"[NAV] Test Selection navigation raised: {type(exc).__name__}: {exc}")
        if not navigated:
            # Keep the cached destination visible even when the normal route
            # raises. _navigate_screen is itself exception-safe and manages
            # current_screen when it succeeds.
            try:
                navigated = bool(HALApplication._navigate_screen(
                    self, source_screen, selection,
                ))
            except Exception as exc:
                print(f"[NAV] Fallback Test Selection navigation raised: {exc}")
        if not navigated:
            # Last-resort visibility avoids leaving the operator with both
            # windows hidden if a paint/layout callback fails.
            try:
                selection.show()
                selection.raise_()
                self.current_screen = selection
                if source_screen is not selection:
                    source_screen.hide()
                navigated = True
            except Exception as exc:
                print(f"[NAV] Could not show cached Test Selection: {exc}")
        if not navigated:
            try:
                QMessageBox.warning(
                    source_screen, "Navigation Error",
                    "Test Selection could not be displayed. Please try Back again.",
                )
            except Exception:
                pass
            return

        binding = self.__dict__.get("_equipment_monitor_binding")
        if binding is not None and binding[1] is source_screen:
            bound_monitor, _bound_screen, disconnected_slot, reconnected_slot = binding
            try:
                bound_monitor.device_disconnected.disconnect(disconnected_slot)
            except (TypeError, RuntimeError):
                pass
            try:
                bound_monitor.device_reconnected.disconnect(reconnected_slot)
            except (TypeError, RuntimeError):
                pass
            self._equipment_monitor_binding = None

        self._equipment_leave_screen = source_screen
        try:
            source_screen._perform_leave_cleanup(selection_screen=selection)
        except Exception as exc:
            print(f"[NAV] Equipment cleanup startup failed: {type(exc).__name__}: {exc}")
            try:
                source_screen._leave_selection_screen = selection
                source_screen._on_leave_cleanup_completed(
                    False, f"Cleanup could not start: {type(exc).__name__}: {exc}", None,
                )
            except Exception:
                try:
                    QMessageBox.warning(
                        selection, "Hardware Cleanup Incomplete",
                        "Cleanup could not start. It will retry automatically; hardware actions remain disabled until cleanup succeeds.",
                    )
                except Exception:
                    pass

    def _on_refresh_thread_finished(self, thread):
        print("[THREAD] SelfTestRefresh FINISHED")
        if thread is not self._self_test_refresh_thread:
            return   # a newer thread has already replaced this one
        if thread.isRunning():
            return   # finished signal fired but isRunning() still true — shouldn't
                      # happen, but never null a possibly-live reference
        self._self_test_refresh_thread = None

    def _on_self_test_refresh_done(self, screen, old_status, new_status):
        crash_event("EQUIPMENT_SELF_TEST_COMPLETED", screen=screen,
                    registry=getattr(getattr(self, "_active_monitor", None), "registry", None),
                    owner=getattr(self, "_psu_owner", None), result="success")
        self.device_status = dict(new_status)

        # Operator may have already clicked Back — screen could be a dead
        # PyQt wrapper for a destroyed C++ object at this point.
        if self.current_screen is not screen:
            monitor = getattr(self, "_active_monitor", None)
            resume = getattr(monitor, "resume_after_self_test", None)
            if callable(resume):
                resume()
            return

        for ui_name, is_connected in new_status.items():
            if ui_name == "DMM (Digital Multimeter)":
                # Repaint from the latest snapshot even when the bool did not
                # transition. This is state-only and intentionally emits no
                # reconnect/disconnect toast.
                try:
                    screen.refresh_device_status_state(ui_name, is_connected)
                except RuntimeError:
                    return
                continue
            was_connected = old_status.get(ui_name, False)
            try:
                if is_connected and not was_connected:
                    screen.on_device_reconnected(ui_name)
                elif not is_connected and was_connected:
                    screen.on_device_disconnected(ui_name, f"{ui_name} not detected during refresh")
            except RuntimeError:
                # screen was closed/deleted mid-refresh — nothing left to update
                return

        # ── Scan is done — unlock Run Self Test buttons, respecting the
        
        #    just-updated per-device connected state (not unconditionally).
        try:
            screen.set_scanning_lock(False)
        except RuntimeError:
            pass

        # ── Resume normal reconnect polling now that _SelfTestRefreshThread's
        #    own CH3/ISTJ sequence is fully done — safe to let _poll_reconnect
        #    take over disconnect recovery again without racing anything.
        monitor = getattr(self, "_active_monitor", None)
        resume = getattr(monitor, "resume_after_self_test", None)
        if callable(resume):
            resume()
        # self._self_test_refresh_thread clearing is now owned exclusively
        # by _on_refresh_thread_finished (Qt's `finished` signal) — do not
        # duplicate it here to avoid racing/clearing a thread object that
        # technically hasn't emitted `finished` yet at this exact instant.

    def _on_self_test_refresh_failed(self, screen, error_message: str):
        """
        The background scan raised — surfaces the failure instead of
        leaving the screen stuck showing pre-scan status with no
        indication anything went wrong.
        """
        crash_event("EQUIPMENT_SELF_TEST_COMPLETED", screen=screen,
                    registry=getattr(getattr(self, "_active_monitor", None), "registry", None),
                    result="failed")
        # Reference clearing owned by _on_refresh_thread_finished, not here.
        if self.current_screen is not screen:
            monitor = getattr(self, "_active_monitor", None)
            resume = getattr(monitor, "resume_after_self_test", None)
            if callable(resume):
                resume()
            return

        # ── Unlock buttons even on failure — otherwise a scan exception
        #    leaves every Run Self Test button permanently disabled with
        #    no way to recover short of leaving and re-entering the screen.
        #    Fall back to the last-known device_status (pre-scan) since the
        #    scan itself didn't produce a trustworthy new one.
        try:
            screen.set_scanning_lock(False)
        except RuntimeError:
            pass

        # ── Resume normal reconnect polling even on failure — otherwise a
        #    scan exception leaves the timer stopped forever, and ISTJ/PSU/
        #    DMM/Oscilloscope disconnects would never be auto-recovered
        #    until the operator leaves and re-enters the screen.
        monitor = getattr(self, "_active_monitor", None)
        resume = getattr(monitor, "resume_after_self_test", None)
        if callable(resume):
            resume()

        try:
            QMessageBox.warning(
                screen,
                "Equipment Refresh Failed",
                f"Fresh device validation failed:\n\n{error_message}\n\n"
                "Device status on screen may be stale. You can try leaving "
                "and re-entering Equipment Self Test to retry.",
            )
        except RuntimeError:
            pass

    # ── Test reports ──────────────────────────────────────────────────────────
    def show_test_reports(self, source_screen=None):
        if self.__dict__.get("_application_exit_requested", False):
            return False
        source = source_screen if source_screen is not None else getattr(self, "current_screen", None)
        reports_screen = TestReportsScreen()
        reports_screen.return_to_test_selection.connect(
            lambda screen=reports_screen: self.show_test_selection(source_screen=screen)
        )
        HALApplication._navigate_screen(self, source, reports_screen)

    def show_unit_test(self, source_screen=None):
        if self.__dict__.get("_application_exit_requested", False):
            return False
        self._visited_test_mode = True
        source = source_screen if source_screen is not None else getattr(self, "current_screen", None)
        selection = getattr(self, "_test_selection_screen", None)
        if (not is_live_widget(selection)
                or source is not selection
                or getattr(selection, "_hardware_coordination_locked", False)):
            return False
        return bool(selection.open_station_selection())


# ============================================================================
# ENTRY POINT
# ============================================================================


def run_application():
    install_crash_logging()
    app = HALApplication()
    crash_event("APPLICATION_STARTED", registry=app.instrument_registry)
    app.aboutToQuit.connect(close_crash_logging)

    results = run_prereq_check()
    dialog = PrereqCheckDialog(results)
    if dialog.exec_() == QDialog.Rejected:
        return 0

    app.show_login()
    return app.exec_()

if __name__ == "__main__":
    sys.exit(run_application())
