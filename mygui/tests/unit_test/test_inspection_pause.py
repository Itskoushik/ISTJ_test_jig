import threading
import inspect
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from types import SimpleNamespace
from PyQt5.QtCore import QObject, pyqtSignal
from PyQt5.QtWidgets import QApplication

from core.inspection_pause import InspectionAwareEvent, InspectionPauseCoordinator, InspectionPauseMixin
from dialogs.graphs_dialog import GraphsDialog
from screens.full_test_screen import FullTestScreen
from screens.single_test_interface import SingleTestScreen


class InspectionPauseCoordinatorTests(unittest.TestCase):
    def test_operator_wait_acknowledges_inspection_then_stays_paused_until_close(self):
        pause = InspectionPauseCoordinator()
        ready = threading.Event()
        operator_event = None
        operations = []

        def checkpoint():
            pause.checkpoint(lambda: False, lambda: False, ready.set)

        operator_event = InspectionAwareEvent(checkpoint, poll_interval=0.005)

        def work():
            operations.append("before operator wait")
            operator_event.wait()
            operations.append("after operator wait")

        pause.request("logs")
        worker = threading.Thread(target=work)
        worker.start()
        self.assertTrue(ready.wait(1), "pause must be acknowledged before opening the log view")
        self.assertEqual(["before operator wait"], operations)
        self.assertFalse(operator_event.is_set())
        pause.release()  # represents the popup closing
        time.sleep(0.03)
        self.assertTrue(worker.is_alive(), "closing inspection must not satisfy operator response")
        self.assertEqual(["before operator wait"], operations)
        operator_event.set()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(["before operator wait", "after operator wait"], operations)

    def test_abort_releases_inspection_aware_operator_wait(self):
        pause = InspectionPauseCoordinator()
        abort = threading.Event()
        operator_event = InspectionAwareEvent(
            lambda: pause.checkpoint(abort.is_set, lambda: False, lambda: None),
            poll_interval=0.005,
        )
        completed = threading.Event()

        def work():
            operator_event.wait()
            completed.set()

        worker = threading.Thread(target=work)
        worker.start()
        abort.set()
        operator_event.set()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertTrue(completed.is_set())

    def _start_checkpoint_worker(self, coordinator, ready_callback, should_cancel=None, other_pause=None):
        outcome = []
        entered = threading.Event()
        should_cancel = should_cancel or (lambda: False)
        other_pause = other_pause or (lambda: False)

        def work():
            entered.set()
            outcome.append(coordinator.checkpoint(should_cancel, other_pause, ready_callback))

        worker = threading.Thread(target=work)
        worker.start()
        self.assertTrue(entered.wait(1))
        return worker, outcome

    def test_pause_waits_for_window_close_then_resumes_once(self):
        pause = InspectionPauseCoordinator()
        self.assertFalse(pause.request("logs"))
        ready = threading.Event()
        worker, outcome = self._start_checkpoint_worker(pause, ready.set)
        self.assertTrue(ready.wait(1))
        self.assertTrue(pause.acknowledged)
        self.assertTrue(worker.is_alive())
        pause.release()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual([True], outcome)

    def test_two_inspection_windows_hold_until_both_close(self):
        pause = InspectionPauseCoordinator()
        pause.request("logs")
        ready = threading.Event()
        worker, outcome = self._start_checkpoint_worker(pause, ready.set)
        self.assertTrue(ready.wait(1))
        self.assertTrue(pause.request("logs"))
        pause.release()
        time.sleep(0.05)
        self.assertTrue(worker.is_alive())
        pause.release()
        worker.join(1)
        self.assertEqual([True], outcome)

    def test_unrelated_recovery_gate_is_not_cleared_or_bypassed(self):
        pause = InspectionPauseCoordinator()
        recovery_ready = threading.Event()
        ready = threading.Event()
        pause.request("logs")
        worker, outcome = self._start_checkpoint_worker(
            pause, ready.set, other_pause=lambda: not recovery_ready.is_set()
        )
        time.sleep(0.15)
        self.assertFalse(ready.is_set())
        self.assertTrue(worker.is_alive())
        recovery_ready.set()
        self.assertTrue(ready.wait(1))
        self.assertTrue(worker.is_alive())
        pause.release()
        worker.join(1)
        self.assertEqual([True], outcome)

    def test_disconnect_cancels_pause_wait_promptly(self):
        pause = InspectionPauseCoordinator()
        disconnected = threading.Event()
        pause.request("logs")
        ready = threading.Event()
        worker, outcome = self._start_checkpoint_worker(
            pause, ready.set, should_cancel=disconnected.is_set
        )
        self.assertTrue(ready.wait(1))
        disconnected.set()
        pause.cancel()
        worker.join(1)
        self.assertEqual([False], outcome)

    def test_abort_cancels_pause_without_releasing_other_gate(self):
        pause = InspectionPauseCoordinator()
        abort = threading.Event()
        pause.request("logs")
        ready = threading.Event()
        worker, outcome = self._start_checkpoint_worker(
            pause, ready.set, should_cancel=abort.is_set
        )
        self.assertTrue(ready.wait(1))
        abort.set()
        pause.cancel()
        worker.join(1)
        self.assertEqual([False], outcome)
        self.assertTrue(abort.is_set())

    def test_request_after_final_checkpoint_becomes_snapshot(self):
        pause = InspectionPauseCoordinator()
        pause.request("logs")
        snapshots = pause.take_pending_snapshots()
        self.assertEqual(["logs"], snapshots)
        self.assertFalse(pause.active)

    def test_inspection_request_does_not_open_before_safe_checkpoint(self):
        class ReadySignal:
            def connect(self, callback):
                self.callback = callback
            def emit(self):
                self.callback()

        class Screen(InspectionPauseMixin):
            def __init__(self):
                self._inspection_ready_signal = ReadySignal()
                self.test_running = True
                self.abort_event = threading.Event()
                self.init_thread = SimpleNamespace(isRunning=lambda: True, finished=None)
                self.psu_thread = None
                self.opened = []
                self._init_inspection_pause()
            def _show_inspection_view(self, kind, paused):
                self.opened.append((kind, paused))

        screen = Screen()
        screen.request_log_inspection()
        self.assertEqual([], screen.opened)
        worker, outcome = self._start_checkpoint_worker(
            screen._inspection_pause,
            screen._inspection_ready_signal.emit,
        )
        deadline = time.time() + 1
        while not screen.opened and time.time() < deadline:
            time.sleep(0.005)
        self.assertEqual([("logs", True)], screen.opened)
        screen._inspection_pause.release()
        worker.join(1)
        self.assertEqual([True], outcome)

    def test_completed_operation_is_not_repeated_after_inspection(self):
        pause = InspectionPauseCoordinator()
        pause.request("logs")
        ready = threading.Event()
        calls = []

        def work():
            calls.append("measurement")
            pause.checkpoint(lambda: False, lambda: False, ready.set)
            calls.append("next step")

        worker = threading.Thread(target=work)
        worker.start()
        self.assertTrue(ready.wait(1))
        self.assertTrue(worker.is_alive())
        self.assertEqual(["measurement"], calls)
        pause.release()
        worker.join(1)
        self.assertEqual(["measurement", "next step"], calls)

    def test_before_start_and_after_completion_open_snapshots_without_mutation(self):
        class ReadySignal:
            def connect(self, callback):
                self.callback = callback
            def emit(self):
                self.callback()

        class Screen(InspectionPauseMixin):
            def __init__(self):
                self._inspection_ready_signal = ReadySignal()
                self.test_running = False
                self.abort_event = threading.Event()
                self.init_thread = SimpleNamespace(isRunning=lambda: False)
                self.psu_thread = None
                self.logs_history = [("12:00:00", "kept log", False)]
                self.opened = []
                self._init_inspection_pause()
            def _show_inspection_view(self, kind, paused):
                self.opened.append((kind, paused))

        screen = Screen()
        original = list(screen.logs_history)
        screen.request_log_inspection()
        self.assertEqual([("logs", False)], screen.opened)
        self.assertEqual(original, screen.logs_history)
        screen.test_running = True  # completion boundary: no worker remains
        screen.request_log_inspection()
        self.assertEqual([("logs", False), ("logs", False)], screen.opened)
        self.assertEqual(original, screen.logs_history)
        screen._disconnect_in_progress = True
        screen.request_log_inspection()
        self.assertEqual([("logs", False), ("logs", False)], screen.opened)

    def test_recovery_gate_raised_during_inspection_blocks_resume(self):
        pause = InspectionPauseCoordinator()
        recovery_active = threading.Event()
        ready = threading.Event()
        pause.request("logs")
        worker, outcome = self._start_checkpoint_worker(
            pause, ready.set, other_pause=recovery_active.is_set
        )
        self.assertTrue(ready.wait(1))
        recovery_active.set()
        pause.release()
        time.sleep(0.15)
        self.assertTrue(worker.is_alive())
        recovery_active.clear()
        worker.join(1)
        self.assertEqual([True], outcome)


class DetailedLogScreenWiringTests(unittest.TestCase):
    def test_existing_safe_abort_checkpoints_are_inspection_checkpoints(self):
        for screen_type in (FullTestScreen, SingleTestScreen):
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(
                    abort_event=threading.Event(),
                    inspection_checkpoint=MagicMock(),
                    _abort_pending_event=threading.Event(),
                    _psu_ready_event=threading.Event(),
                )
                screen._abort_pending_event.set()
                screen._psu_ready_event.set()
                screen_type.check_abort(screen)
                screen.inspection_checkpoint.assert_called_once_with()

    def test_both_existing_log_buttons_request_log_inspection(self):
        for screen_type in (FullTestScreen, SingleTestScreen):
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(request_log_inspection=MagicMock())
                screen_type.open_logs_window(screen)
                screen.request_log_inspection.assert_called_once_with()

    def test_single_graph_button_requests_coordinated_inspection_and_full_has_no_action(self):
        screen = SimpleNamespace(request_inspection=MagicMock())
        SingleTestScreen.open_graphs_window(screen)
        screen.request_inspection.assert_called_once_with("graphs")

        self.assertFalse(hasattr(FullTestScreen, "open_graphs_window"))
        full_source = inspect.getsource(FullTestScreen)
        self.assertNotIn("graphs_btn", full_source)
        self.assertNotIn('request_inspection("graphs")', full_source)

    def test_request_racing_with_worker_finish_opens_snapshot(self):
        class ReadySignal:
            def connect(self, callback):
                self.callback = callback
            def emit(self):
                self.callback()

        class FinishedSignal:
            def connect(self, callback):
                self.callback = callback

        states = iter((True, False, False))

        class Screen(InspectionPauseMixin):
            def __init__(self):
                self._inspection_ready_signal = ReadySignal()
                self.test_running = True
                self.abort_event = threading.Event()
                self.init_thread = SimpleNamespace(isRunning=lambda: next(states, False), finished=FinishedSignal())
                self.psu_thread = None
                self.logs_history = []
                self.log_text = SimpleNamespace(toPlainText=lambda: "")
                self.opened = []
                self._init_inspection_pause()
            def _show_inspection_view(self, kind, paused):
                self.opened.append((kind, paused))

        screen = Screen()
        screen.request_log_inspection()
        self.assertEqual([("logs", False)], screen.opened)
        self.assertFalse(screen._inspection_pause.active)

    def test_graph_view_opens_after_checkpoint_and_closing_resumes_once(self):
        class Signal:
            def connect(self, callback):
                self.callback = callback
            def emit(self):
                self.callback()

        class Dialog:
            instance = None
            def __init__(self, parent, logs_history, inspection_status):
                self.parent = parent
                self.logs_history = logs_history
                self.inspection_status = inspection_status
                self.closed = Signal()
                self.show_count = 0
                Dialog.instance = self
            def show(self):
                self.show_count += 1

        ready = threading.Event()

        class ReadySignal:
            def connect(self, callback):
                self.callback = callback
            def emit(self):
                ready.set()

        class Screen(InspectionPauseMixin):
            def __init__(self):
                self._inspection_ready_signal = ReadySignal()
                self.test_running = True
                self.abort_event = threading.Event()
                self.init_thread = SimpleNamespace(isRunning=lambda: True)
                self.psu_thread = None
                self.logs_history = []
                self.log_text = SimpleNamespace(toPlainText=lambda: "")
                self._init_inspection_pause()

        screen = Screen()
        with patch("dialogs.graphs_dialog.GraphsDialog", Dialog):
            screen.request_inspection("graphs")
            worker, outcome = InspectionPauseCoordinatorTests()._start_checkpoint_worker(
                screen._inspection_pause, screen._inspection_ready_signal.emit
            )
            self.assertTrue(ready.wait(1))
            screen._present_inspection_windows()
            dialog = Dialog.instance
            self.assertIs(dialog.logs_history, screen.logs_history)
            self.assertEqual("Test Paused for Inspection - live measurements", dialog.inspection_status)
            self.assertEqual(1, dialog.show_count)
            self.assertTrue(worker.is_alive())
            screen.logs_history.append(("12:00:00", "Voltage: 1V PASS", False))
            self.assertEqual(1, len(dialog.logs_history))
            dialog.closed.emit()
            dialog.closed.emit()
            worker.join(1)
            self.assertFalse(worker.is_alive())
            self.assertEqual([True], outcome)

    def test_log_viewer_close_releases_only_its_pause_once_and_preserves_files(self):
        class Signal:
            def connect(self, callback):
                self.callback = callback
            def emit(self):
                self.callback()

        class Dialog:
            instance = None
            def __init__(self, parent, logs_data, inspection_status):
                self.parent = parent
                self.logs_data = logs_data
                self.inspection_status = inspection_status
                self.closed = Signal()
                self.show_count = 0
                Dialog.instance = self
            def show(self):
                self.show_count += 1

        class ReadySignal:
            def connect(self, callback):
                self.callback = callback
            def emit(self):
                ready.set()

        ready = threading.Event()

        class Screen(InspectionPauseMixin):
            def __init__(self):
                self._inspection_ready_signal = ReadySignal()
                self.test_running = True
                self.abort_event = threading.Event()
                self._psu_ready_event = threading.Event()
                self._psu_ready_event.set()
                self._abort_pending_event = threading.Event()
                self._abort_pending_event.set()
                self.init_thread = SimpleNamespace(isRunning=lambda: True)
                self.psu_thread = None
                self.logs_history = [("12:00:00", "saved row", False)]
                self.log_text = SimpleNamespace(toPlainText=lambda: "")
                self._init_inspection_pause()

        screen = Screen()
        logs_before = list(screen.logs_history)
        with tempfile.TemporaryDirectory() as temp_dir:
            report = Path(temp_dir) / "report.xlsx"
            report.write_bytes(b"mock report contents")
            report_before = report.read_bytes()
            with patch("dialogs.logs_viewer_dialog.LogsViewerDialog", Dialog):
                screen.request_log_inspection()
                worker, outcome = InspectionPauseCoordinatorTests()._start_checkpoint_worker(
                    screen._inspection_pause, screen._inspection_ready_signal.emit
                )
                self.assertTrue(ready.wait(1))
                screen._present_inspection_windows()
                dialog = Dialog.instance
                self.assertEqual("Test Paused for Inspection", dialog.inspection_status)
                self.assertTrue(worker.is_alive())
                self.assertEqual(logs_before, screen.logs_history)
                self.assertEqual(logs_before, dialog.logs_data)
                dialog.closed.emit()
                dialog.closed.emit()  # a repeated close notification must not double-release
                worker.join(1)
                self.assertFalse(worker.is_alive())
                self.assertEqual([True], outcome)
            self.assertEqual(report_before, report.read_bytes())



    def test_worker_ready_signal_opens_view_on_gui_thread_without_blocking_it(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])

        class Screen(QObject, InspectionPauseMixin):
            _inspection_ready_signal = pyqtSignal()
            def __init__(self):
                super().__init__()
                self.test_running = True
                self.abort_event = threading.Event()
                self.init_thread = SimpleNamespace(isRunning=lambda: True)
                self.psu_thread = None
                self.opened_on = None
                self._init_inspection_pause()
            def _show_inspection_view(self, kind, paused):
                self.opened_on = (threading.current_thread(), kind, paused)

        screen = Screen()
        gui_thread = threading.current_thread()
        screen.request_inspection("logs")
        worker, outcome = InspectionPauseCoordinatorTests()._start_checkpoint_worker(
            screen._inspection_pause, screen._inspection_ready_signal.emit
        )
        deadline = time.time() + 1
        while screen.opened_on is None and time.time() < deadline:
            app.processEvents()
            time.sleep(0.005)
        self.assertIsNotNone(screen.opened_on)
        self.assertIs(screen.opened_on[0], gui_thread)
        self.assertEqual(("logs", True), screen.opened_on[1:])
        self.assertTrue(worker.is_alive())
        screen._inspection_pause.release()
        worker.join(1)
        self.assertEqual([True], outcome)


class GraphLogParsingTests(unittest.TestCase):
    def test_malformed_nonfinite_and_mixed_units_are_safe(self):
        ohm = chr(0x03a9)
        history = [
            ("12:00:00", "Voltage: 500mV PASS", False),
            ("12:00:01", "Voltage: 2V FAIL", True),
            ("12:00:01", "Voltage: 1.25e-3V PASS", False),
            ("12:00:02", f"Resistance: 2m{ohm} PASS", False),
            ("12:00:03", f"Resistance: 2M{ohm} PASS", False),
            ("12:00:04", "Voltage: nan V PASS", False),
            ("12:00:05", "broken", False),
            ("bad",),
            None,
        ]
        parser = SimpleNamespace(logs_history=history, _VOLT_PAT=GraphsDialog._VOLT_PAT, _RES_PAT=GraphsDialog._RES_PAT, _APX_PAT=GraphsDialog._APX_PAT, _ALL_PAT=GraphsDialog._ALL_PAT)
        voltage = GraphsDialog._parse_logs(parser, 0)
        resistance = GraphsDialog._parse_logs(parser, 1)
        self.assertEqual([0.5, 2.0, 0.00125], [row["value"] for row in voltage])
        self.assertEqual(["V", "V", "V"], [row["si_unit"] for row in voltage])
        self.assertEqual([ohm, ohm], [row["si_unit"] for row in resistance])
        self.assertEqual([0.002, 2_000_000], [row["value"] for row in resistance])

    def test_empty_history_returns_no_graph_points(self):
        self.assertEqual([], GraphsDialog._parse_logs(SimpleNamespace(logs_history=[], _VOLT_PAT=GraphsDialog._VOLT_PAT, _RES_PAT=GraphsDialog._RES_PAT, _APX_PAT=GraphsDialog._APX_PAT, _ALL_PAT=GraphsDialog._ALL_PAT), 3))


if __name__ == "__main__":
    unittest.main()
