"""
SelfTestPSUHost
===============

Adapter that lets SelfTestWorker (equipment_self_check_screen.py) drive a
PSUAutomation instance. Per design decision: PSU reconnect during a
self-test is HEADLESS — no OperatorInfoPopup dialogs (SelfTestWorker has
no parent widget to anchor one to). Instead, reconnect prompts are routed
through the worker's existing operator_signal (title, message, image_path)
the same way self_audio_analyser.py already does for its own operator
prompts, and through log_signal for everything else.

Usage inside SelfTestWorker.__init__:

    from psu.psu_automation import PSUAutomation
    from psu.self_test_psu_host import SelfTestPSUHost

    self.psu_host = SelfTestPSUHost(self)
    self.psu = PSUAutomation(self.psu_host)

Then in self_psu.py / any self-test module:

    screen.psu.worker_channel_1()
    screen.psu.psu_send_command("...")
"""

from threading import Event
from threading import Condition

from PyQt5.QtCore import QObject, pyqtSignal

from psu.psu_automation import PSUAutomationHost


class PSURecoveryRequest(QObject):
    """Thread-safe operator decision for one active-self-test PSU recovery."""
    status_changed = pyqtSignal(str, str)

    def __init__(self, failure_reason: str):
        super().__init__()
        self._condition = Condition()
        self._action = None
        self._closed = Event()
        self.failure_reason = str(failure_reason)

    def choose_retry(self):
        with self._condition:
            if self._action is None:
                self._action = "retry"
                self._condition.notify_all()

    def choose_cancel(self):
        with self._condition:
            if self._action is None:
                self._action = "cancel"
                self._condition.notify_all()

    def wait_for_action(self, is_aborted):
        with self._condition:
            while self._action is None and not is_aborted():
                self._condition.wait(0.1)
            action, self._action = self._action, None
            return action or "aborted"

    def set_status(self, status: str, detail: str = ""):
        self.status_changed.emit(str(status), str(detail))

    def acknowledge_closed(self):
        self._closed.set()

    def wait_closed(self, is_aborted):
        while not self._closed.wait(0.1):
            if is_aborted():
                return False
        return True


class SelfTestPSUHost(PSUAutomationHost):
    def __init__(self, worker):
        # worker is a SelfTestWorker instance — has log_signal, operator_signal,
        # and _operator_event (threading.Event) already, per
        # equipment_self_check_screen.py.
        self.worker = worker
        self._abort_event = Event()

    def log(self, message: str, is_error: bool = False):
        upper = str(message).upper()
        if any(token in upper for token in (
            "PSU RECONNECT", "PSU RECONNECTED", "PSU DISCONNECTED",
            "PSU READY", "STM32 SYNC FAILED AFTER PSU RESTORE",
            "STM32 SYNC ERROR",
        )):
            print(f"[DEVICE RECOVERY] {message}", flush=True)
            return
        self.worker._prestep_log(message, is_error)

    def is_aborted(self) -> bool:
        worker_abort = getattr(self.worker, "abort_event", None)
        return self._abort_event.is_set() or bool(
            worker_abort is not None and worker_abort.is_set()
        )

    def request_abort(self):
        """Call this if a self-test needs to bail out of a PSU wait early."""
        self._abort_event.set()

    def notify_disconnect_toast(self):
        # Headless by design — no toast widget without a parent window.
        # The log() call in _background_reconnect already records this.
        pass

    def request_operator_ack(self, title: str, message: str):
        title_upper = str(title).upper()
        if any(token in title_upper for token in (
            "PSU RECONNECTED SUCCESSFULLY", "PSU CONNECTED SUCCESSFULLY",
        )):
            print(f"[DEVICE RECOVERY] {title}: PSU session validated and published", flush=True)
            return
        # Reuse the worker's existing operator prompt channel — no image,
        # since this isn't an instructional step, just an acknowledgement gate.
        if self.is_aborted():
            from core.test_abort import TestAbortRequested
            raise TestAbortRequested()
        self.worker._operator_event.clear()
        self.worker.operator_signal.emit(title, message, "")
        while not self.worker._operator_event.wait(timeout=0.1):
            if self.is_aborted():
                from core.test_abort import TestAbortRequested
                raise TestAbortRequested()
        if self.is_aborted():
            from core.test_abort import TestAbortRequested
            raise TestAbortRequested()

    def on_reconnect_failed(self):
        self.worker._psu_recovery_cancelled = True
        self._request_cooperative_abort()

    def _request_cooperative_abort(self):
        """Run the existing dialog abort path on the GUI thread when present."""
        signal = getattr(self.worker, "psu_recovery_abort_signal", None)
        acknowledgement = getattr(self.worker, "_psu_abort_ack_event", None)
        if (signal is not None and acknowledgement is not None
                and getattr(self.worker, "_psu_abort_signal_connected", False)):
            acknowledgement.clear()
            signal.emit()
            while not acknowledgement.wait(0.1):
                if self.worker.abort_event.is_set():
                    break
            return
        self._abort_event.set()
        abort_event = getattr(self.worker, "abort_event", None)
        if abort_event is not None:
            abort_event.set()
        gate = getattr(self.worker, "_execution_gate", None)
        if gate is not None:
            gate.clear()
        operator_event = getattr(self.worker, "_operator_event", None)
        if operator_event is not None:
            operator_event.set()

    def on_psu_session_replaced(self, handle, resource_manager, owner):
        return self.worker._publish_psu_session(handle, resource_manager, owner)

    def on_psu_session_disconnected(self, error):
        self.worker._mark_psu_disconnected(error)

    def validate_psu_session(self):
        """Synchronize this borrower with DeviceMonitor's authoritative PSU session."""
        monitor = getattr(self.worker, "_monitor", None)
        if monitor is None or not hasattr(monitor, "registry"):
            return None
        session = monitor.registry.get("psu")
        if not session.connected or session.handle is None:
            return False
        if self.worker.psu.psu_inst is not session.handle:
            self.worker.psu.bind_session(
                session.handle, session.resource_manager,
                owner=session.resource_manager_owner,
                io_lock=session.io_lock or getattr(monitor, "_psu_lock", None),
            )
        return True

    def recover_psu_session(self, stale_handle, error):
        """Recover through DeviceMonitor; wait for explicit Retry/Cancel on failure."""
        monitor = getattr(self.worker, "_monitor", None)
        self.worker.log_signal.emit(
            "[PSU] Communication interrupted. Attempting automatic recovery...",
            False,
        )
        failure = f"{type(error).__name__}: {error}"

        def attempt_recovery():
            nonlocal failure
            if monitor is None or not hasattr(monitor, "recover_psu_for_active_self_test"):
                failure = "Shared DeviceMonitor PSU recovery is unavailable."
                return False
            try:
                recovered = monitor.recover_psu_for_active_self_test(stale_handle, error)
            except Exception as exc:
                failure = f"{type(exc).__name__}: {exc}"
                from core.terminal_logging import safe_print
                safe_print(
                    f"[PSU RECOVERY DIAGNOSTIC] DeviceMonitor recovery raised: {failure}",
                    flush=True,
                )
                return False
            if not recovered:
                failure = getattr(monitor, "_last_psu_recovery_failure_reason", None) or failure
                return False
            session = monitor.registry.get("psu")
            if not session.connected or session.handle is None:
                failure = "Recovery did not publish a connected PSU session."
                return False
            generation = session.generation
            self.worker.psu.bind_session(
                session.handle, session.resource_manager,
                owner=session.resource_manager_owner,
                io_lock=session.io_lock or getattr(monitor, "_psu_lock", None),
            )
            confirmed = monitor.registry.get("psu")
            if (not confirmed.connected or confirmed.handle is not session.handle
                    or confirmed.generation != generation):
                self.worker.psu.bind_session(None)
                failure = "PSU registry session changed before worker binding completed."
                return False
            self.worker.log_signal.emit(
                "[PSU] Connection restored. Resuming the interrupted operation.",
                False,
            )
            return True

        if self.is_aborted():
            from core.test_abort import TestAbortRequested
            raise TestAbortRequested()
        if attempt_recovery():
            return True
        from core.terminal_logging import safe_print
        safe_print(
            f"[PSU RECOVERY DIAGNOSTIC] Automatic recovery failed; "
            f"operation remains pending: {failure}", flush=True,
        )
        self.worker.log_signal.emit(
            "[PSU] Automatic recovery was unsuccessful. Waiting for operator action.",
            False,
        )
        request = PSURecoveryRequest(failure)
        popup_signal = getattr(self.worker, "psu_recovery_popup_signal", None)
        if (popup_signal is not None
                and getattr(self.worker, "_psu_popup_signal_connected", False)):
            popup_signal.emit(request)
        else:
            # A host without the Equipment Self Check UI cannot offer a choice.
            self._request_cooperative_abort()
            from core.test_abort import TestAbortRequested
            raise TestAbortRequested()

        while True:
            action = request.wait_for_action(self.is_aborted)
            if action == "aborted" or self.is_aborted():
                from core.test_abort import TestAbortRequested
                raise TestAbortRequested()
            if action == "cancel":
                self.worker._psu_recovery_cancelled = True
                self.worker.log_signal.emit(
                    "[PSU] Recovery cancelled. Stopping the self-test safely.", False,
                )
                self._request_cooperative_abort()
                from core.test_abort import TestAbortRequested
                raise TestAbortRequested()
            request.set_status("Checking PSU connection...", failure)
            self.worker.log_signal.emit("[PSU] Retrying the connection...", False)
            if attempt_recovery():
                request.set_status("PSU reconnected successfully", "")
                if (getattr(self.worker, "_psu_popup_close_ack_required", False)
                        and not request.wait_closed(self.is_aborted)):
                    from core.test_abort import TestAbortRequested
                    raise TestAbortRequested()
                return True
            safe_print(
                f"[PSU RECOVERY DIAGNOSTIC] Operator retry failed: {failure}",
                flush=True,
            )
            self.worker.log_signal.emit(
                "[PSU] Connection is still unavailable. You can retry or cancel the self-test.",
                False,
            )
            request.set_status("PSU is still unavailable. Correct the connection and retry.", failure)

    def pause_device_listeners(self):
        # SelfTestWorker doesn't own device_listeners (that lives on the
        # screen). Nothing to pause here.
        pass

    def restore_device_listener(self, listener):
        # Self-test PSU reconnect doesn't need to hand the listener back
        # anywhere — it's transient for the duration of this test.
        pass
