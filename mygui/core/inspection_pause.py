"""Cooperative test-thread pause coordination for non-invasive inspection UI."""

import threading
import time


class InspectionAwareEvent(threading.Event):
    """Event whose worker waits remain responsive to inspection requests."""

    def __init__(self, checkpoint, poll_interval=0.05):
        super().__init__()
        self._inspection_checkpoint = checkpoint
        self._inspection_poll_interval = poll_interval

    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return self.is_set()
            interval = self._inspection_poll_interval
            if remaining is not None:
                interval = min(interval, remaining)
            super().wait(interval)
            if self.is_set():
                return True
            self._inspection_checkpoint()
        return True


class InspectionPauseCoordinator:
    """Wait at explicit safe checkpoints while inspection windows are open."""

    def __init__(self):
        self._condition = threading.Condition()
        self._pending = []
        self._window_count = 0
        self._acknowledged = False
        self._cancelled = False

    @property
    def active(self):
        with self._condition:
            return self._window_count > 0

    @property
    def acknowledged(self):
        with self._condition:
            return self._acknowledged

    def request(self, kind):
        with self._condition:
            if self._cancelled:
                return False
            self._pending.append(kind)
            self._window_count += 1
            self._condition.notify_all()
            return self._acknowledged

    def take_pending(self):
        with self._condition:
            pending, self._pending = self._pending, []
            return pending

    def take_pending_snapshots(self):
        with self._condition:
            pending, self._pending = self._pending, []
            self._window_count = max(0, self._window_count - len(pending))
            self._condition.notify_all()
            return pending

    def release(self):
        with self._condition:
            if self._window_count:
                self._window_count -= 1
            self._condition.notify_all()

    def cancel(self):
        with self._condition:
            self._cancelled = True
            self._pending.clear()
            self._condition.notify_all()

    def reset(self):
        with self._condition:
            self._pending.clear()
            self._window_count = 0
            self._acknowledged = False
            self._cancelled = False
            self._condition.notify_all()

    def checkpoint(self, should_cancel, other_pause_active, ready_callback):
        """Acknowledge a pause, then wait without consuming unrelated pause state."""
        with self._condition:
            if not self._window_count:
                return True
            while not self._cancelled and not should_cancel() and other_pause_active():
                self._condition.wait(timeout=0.1)
            if self._cancelled or should_cancel():
                return False
            self._acknowledged = True

        # This emits the screen's Qt signal from the worker thread. Qt queues the
        # connected GUI slot to the screen's owning thread.
        ready_callback()

        with self._condition:
            while not self._cancelled and not should_cancel():
                if not self._window_count and not other_pause_active():
                    break
                self._condition.wait(timeout=0.1)
            cancelled = self._cancelled or should_cancel()
            self._acknowledged = False
            return not cancelled


class InspectionPauseMixin:
    """Screen integration for a dedicated cooperative inspection pause."""

    def _init_inspection_pause(self):
        self._inspection_pause = InspectionPauseCoordinator()
        self._inspection_dialogs = {}
        self._inspection_finish_connections = set()
        self._inspection_ready_signal.connect(self._present_inspection_windows)

    def _inspection_worker_is_active(self):
        if not getattr(self, "test_running", False):
            return False
        if self._inspection_should_cancel():
            return False
        for name in ("init_thread", "psu_thread"):
            thread = getattr(self, name, None)
            try:
                if thread is not None and thread.isRunning():
                    return True
            except RuntimeError:
                pass
        return False

    def _inspection_should_cancel(self):
        event = getattr(self, "abort_event", None)
        return bool(
            (event is not None and event.is_set())
            or getattr(self, "_disconnect_in_progress", False)
            or getattr(self, "_psu_shutdown_in_progress", False)
            or getattr(self, "_user_abort_cleanup_active", False)
        )

    def _inspection_other_pause_active(self):
        abort_gate = getattr(self, "_abort_pending_event", None)
        ready_gate = getattr(self, "_psu_ready_event", None)
        return bool(
            (abort_gate is not None and not abort_gate.is_set())
            or (ready_gate is not None and not ready_gate.is_set())
        )

    def _inspection_checkpoint_from_wait(self):
        """Wait callbacks may be used on the GUI thread; never block it."""
        from PyQt5.QtCore import QThread

        try:
            if QThread.currentThread() == self.thread():
                return
        except (AttributeError, RuntimeError):
            pass
        self.inspection_checkpoint()

    def request_inspection(self, kind):
        """Open an inspection view as a snapshot or pause the active test safely."""
        if self._inspection_should_cancel():
            return
        if not self._inspection_worker_is_active():
            self._show_inspection_view(kind, paused=False)
            return

        self._inspection_pause.request(kind)
        self._watch_inspection_worker_finish()
        if self._inspection_pause.acknowledged:
            self._inspection_ready_signal.emit()

        # A worker can finish between the active check and finished-signal
        # hookup. Recheck after hookup so a post-checkpoint request becomes a
        # snapshot instead of remaining queued indefinitely.
        if not self._inspection_worker_is_active():
            self._inspection_worker_finished()

    def request_log_inspection(self):
        """Compatibility entry point used by both screens' Detailed Log action."""
        self.request_inspection("logs")

    def _watch_inspection_worker_finish(self):
        for name in ("init_thread", "psu_thread"):
            thread = getattr(self, name, None)
            if thread is None:
                continue
            try:
                if not thread.isRunning() or id(thread) in self._inspection_finish_connections:
                    continue
                thread.finished.connect(self._inspection_worker_finished)
                self._inspection_finish_connections.add(id(thread))
            except (RuntimeError, AttributeError):
                continue

    def _inspection_worker_finished(self):
        # A request can arrive after the final safe checkpoint. Once the worker
        # is done, satisfy those requests as ordinary snapshots, never waits.
        if self._inspection_worker_is_active():
            return
        for kind in self._inspection_pause.take_pending_snapshots():
            self._show_inspection_view(kind, paused=False)

    def inspection_checkpoint(self):
        """Pause only at explicit boundaries after complete hardware operations."""
        resumed = self._inspection_pause.checkpoint(
            self._inspection_should_cancel,
            self._inspection_other_pause_active,
            self._inspection_ready_signal.emit,
        )
        if not resumed and self._inspection_should_cancel():
            raise Exception("TEST_ABORTED_BY_USER")

    def _present_inspection_windows(self):
        for kind in self._inspection_pause.take_pending():
            if self._inspection_should_cancel():
                self._inspection_pause.release()
                continue
            self._show_inspection_view(kind, paused=True)

    def _show_inspection_view(self, kind, paused):
        if kind == "graphs":
            from dialogs.graphs_dialog import GraphsDialog

            status = (
                "Test Paused for Inspection - live measurements"
                if paused else "Snapshot - test is not running"
            )
            dialog = GraphsDialog(
                self,
                logs_history=getattr(self, "logs_history", []),
                inspection_status=status,
            )
        else:
            from dialogs.logs_viewer_dialog import LogsViewerDialog

            status = "Test Paused for Inspection" if paused else "Snapshot - test is not running"
            logs_data = list(getattr(self, "logs_history", []))
            if not logs_data:
                logs_data = [("", self.log_text.toPlainText(), False)]
            dialog = LogsViewerDialog(
                self, logs_data=logs_data, inspection_status=status,
            )

        if paused:
            key = id(dialog)
            self._inspection_dialogs[key] = dialog
            dialog.closed.connect(lambda dialog_key=key: self._inspection_window_closed(dialog_key))
        dialog.show()

    def _inspection_window_closed(self, key):
        if self._inspection_dialogs.pop(key, None) is not None:
            self._inspection_pause.release()

    def _cancel_inspection_pause(self):
        self._inspection_pause.cancel()

    def _reset_inspection_pause(self):
        for dialog in tuple(self._inspection_dialogs.values()):
            try:
                dialog.close()
            except RuntimeError:
                pass
        self._inspection_dialogs.clear()
        self._inspection_pause.reset()
        self._inspection_finish_connections.clear()
