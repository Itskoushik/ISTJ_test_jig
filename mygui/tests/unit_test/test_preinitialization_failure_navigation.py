"""Regression coverage for the one-action pre-initialization failure route."""

import os
import threading
import unittest
from unittest.mock import MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QPushButton, QWidget

from core.startup_failure_cleanup import StartupFailureCleanupThread
from dialogs.device_initialization_failure import DeviceInitializationFailureDialog
from screens.connection_screen import ConnectionScreen


class StartupFailureNavigationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_dialog_has_exactly_one_action(self):
        dialog = DeviceInitializationFailureDialog()
        actions = dialog.findChildren(QPushButton)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].text(), "Return to Connection Screen")
        dialog.close()

    def test_window_close_requests_the_same_return_action(self):
        dialog = DeviceInitializationFailureDialog()
        requested = []
        dialog.return_requested.connect(lambda: requested.append(True))
        dialog.show()
        dialog.close()
        self.app.processEvents()
        self.assertEqual(requested, [True])
        self.assertTrue(dialog.isVisible())
        dialog.accept()

    def test_dialog_shows_failed_device_names(self):
        from core.startup_failure_cleanup import show_startup_failure_dialog

        screen = QWidget()
        screen._startup_hardware_status = {"PSU": True, "DMM": False}
        dialog = show_startup_failure_dialog(screen)
        self.assertEqual(dialog.failed_devices_label.text(), "• DMM")
        dialog.accept()
        screen.close()

    def test_connection_screen_log_clear_resets_visible_and_memory_logs(self):
        screen = ConnectionScreen.__new__(ConnectionScreen)
        screen.log_text = MagicMock()
        screen.logger = MagicMock()
        screen.detailed_logger = MagicMock()
        screen.failure_details = {"DMM": {"Reason": "missing"}}

        ConnectionScreen.clear_connection_logs(screen)

        screen.log_text.clear.assert_called_once()
        screen.logger.clear.assert_called_once()
        screen.detailed_logger.clear.assert_called_once()
        self.assertEqual(screen.failure_details, {})

    def test_cleanup_stops_local_workers_without_mutating_shared_sessions(self):
        class CooperativeWorker:
            def __init__(self):
                self.stop_event = threading.Event()
                self.thread = threading.Thread(target=self.stop_event.wait, daemon=True)

            def start(self):
                self.thread.start()

            def stop(self):
                self.stop_event.set()

            def is_alive(self):
                return self.thread.is_alive()

            def join(self, timeout=None):
                self.thread.join(timeout)

        screen = QWidget()
        owner = object()
        psu_handle = object()
        dmm_handle = object()
        scope_handle = object()
        screen.psu_owner = owner
        screen.psu_inst = psu_handle
        screen.dmm_inst = dmm_handle
        screen.osc_conn = MagicMock(instrument=scope_handle)
        screen.abort_event = threading.Event()
        screen.operator_event = threading.Event()
        screen._reconnect_event = threading.Event()
        screen.voltage_stop_event = threading.Event()
        listener = CooperativeWorker()
        listener.start()
        reconnect_worker = CooperativeWorker()
        reconnect_worker.start()
        screen.device_listeners = [listener]
        screen.voltage_monitor_thread = None
        screen.init_thread = None
        screen.psu_thread = None
        screen._abort_wait_thread = None
        screen._startup_preparation_thread = None
        screen._psu_reconnect_thread = reconnect_worker

        worker = StartupFailureCleanupThread(screen)
        results = []
        worker.completed.connect(lambda ok, message: results.append((ok, message)))
        worker.start()
        self.assertTrue(worker.wait(3000))
        self.app.processEvents()
        self.assertEqual(results, [(True, "")])
        self.assertIs(screen.psu_owner, owner)
        self.assertIs(screen.psu_inst, psu_handle)
        self.assertIs(screen.dmm_inst, dmm_handle)
        self.assertIs(screen.osc_conn.instrument, scope_handle)
        self.assertTrue(screen.abort_event.is_set())
        self.assertFalse(listener.is_alive())
        self.assertFalse(reconnect_worker.is_alive())
        screen.close()


if __name__ == "__main__":
    unittest.main()
