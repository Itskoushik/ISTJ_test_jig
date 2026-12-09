"""Cooperative cleanup for a test that failed before initialization began."""

import threading

from PyQt5.QtCore import QThread, pyqtSignal
from dialogs.device_initialization_failure import DeviceInitializationFailureDialog


class StartupFailureCleanupThread(QThread):
    """Stop screen-owned workers while preserving shared instrument sessions."""

    completed = pyqtSignal(bool, str)

    def __init__(self, screen):
        super().__init__(screen)
        self.screen = screen

    @staticmethod
    def _running(worker):
        try:
            return bool(worker and (worker.isRunning() if hasattr(worker, "isRunning")
                                    else worker.is_alive()))
        except RuntimeError:
            return False

    def _stop_and_wait(self, worker, label, timeout_ms=10000):
        if worker is None or worker is self:
            return True, ""
        if not self._running(worker):
            return True, ""
        for method_name in ("stop", "requestInterruption", "pause"):
            method = getattr(worker, method_name, None)
            if callable(method):
                try:
                    method()
                except (RuntimeError, TypeError):
                    pass
                if method_name != "pause":
                    break
        try:
            if hasattr(worker, "wait"):
                stopped = bool(worker.wait(timeout_ms))
            else:
                worker.join(timeout_ms / 1000)
                stopped = not worker.is_alive()
        except (RuntimeError, AttributeError):
            stopped = not self._running(worker)
        return stopped, "" if stopped else f"{label} is still running."

    def run(self):
        screen = self.screen
        try:
            # Cancel only test-screen reconnect work. The shared ConnectionWorker,
            # DeviceMonitor, registry and instrument handles stay owned by the app.
            for name in ("abort_event", "operator_event", "_reconnect_event"):
                event = getattr(screen, name, None)
                if event is not None and hasattr(event, "set"):
                    event.set()
            generation = getattr(screen, "_reconnect_generation", None)
            if generation is not None:
                screen._reconnect_generation = generation + 1
            stop_event = getattr(screen, "voltage_stop_event", None)
            if stop_event is not None:
                stop_event.set()

            # Stop screen-owned listeners; never stop the application DeviceMonitor.
            listeners = list(getattr(screen, "device_listeners", ()) or ())
            for listener in listeners:
                for method_name in ("stop", "pause"):
                    method = getattr(listener, method_name, None)
                    if callable(method):
                        try:
                            method()
                        except (RuntimeError, TypeError):
                            pass
                        break

            workers = (
                (getattr(screen, "_startup_preparation_thread", None), "Startup precheck"),
                (getattr(screen, "voltage_monitor_thread", None), "Voltage monitor"),
                (getattr(screen, "init_thread", None), "Initialization worker"),
                (getattr(screen, "psu_thread", None), "PSU worker"),
                (getattr(screen, "_abort_wait_thread", None), "Abort cleanup worker"),
                (getattr(screen, "_psu_reconnect_thread", None), "PSU reconnect worker"),
                *[(listener, "Device listener") for listener in listeners],
            )
            for worker, label in workers:
                stopped, diagnostic = self._stop_and_wait(worker, label)
                if not stopped:
                    self.completed.emit(False, diagnostic)
                    return
            self.completed.emit(True, "")
        except Exception as exc:
            self.completed.emit(False, f"Worker cleanup failed: {type(exc).__name__}: {exc}")


def show_startup_failure_dialog(screen):
    """Prompt for the sole precheck-failure action, then clean and navigate."""
    dialog = DeviceInitializationFailureDialog(screen)
    screen._startup_failure_dialog = dialog
    failed = [
        name for name, connected in getattr(screen, "_startup_hardware_status", {}).items()
        if connected is False
    ]
    if not failed:
        error = str(getattr(screen, "_startup_failure_detail", "")).lower()
        known = (
            ("psu", "PSU"), ("power supply", "PSU"), ("dmm", "DMM"),
            ("oscilloscope", "Oscilloscope"), ("microcontroller", "Microcontroller (ISTJ)"),
            ("istj", "Microcontroller (ISTJ)"),
        )
        failed = [label for fragment, label in known if fragment in error]
    dialog.failed_devices_label.setText(
        "\n".join(f"• {name}" for name in dict.fromkeys(failed))
        if failed else "• Device could not be identified from startup diagnostics"
    )

    def begin_cleanup():
        if dialog._cleanup_active:
            return
        dialog.set_cleanup_active(True)
        dialog.message_label.setText("Stopping test workers safely before returning…")
        cleanup = StartupFailureCleanupThread(screen)
        screen._startup_failure_cleanup_thread = cleanup
        outcome = {"result": None}

        def finished(ok, diagnostic):
            outcome["result"] = (ok, diagnostic)

        def finalize_cleanup():
            ok, diagnostic = outcome["result"] or (False, "Worker cleanup did not report a result.")
            if not ok:
                dialog.message_label.setText(
                    f"{diagnostic} Select Return or close this window to retry cleanup."
                )
                dialog.set_cleanup_active(False)
                screen._startup_failure_cleanup_thread = None
                return
            history = getattr(screen, "logs_history", None)
            if history is not None:
                history.clear()
            log_view = getattr(screen, "log_text", None)
            if log_view is not None:
                log_view.clear()
            screen._startup_precheck_failure_return = True
            dialog.accept()
            screen.return_to_connection.emit()

        cleanup.completed.connect(finished)
        cleanup.finished.connect(finalize_cleanup)
        cleanup.start()

    dialog.return_requested.connect(begin_cleanup)
    dialog.show()
    return dialog
