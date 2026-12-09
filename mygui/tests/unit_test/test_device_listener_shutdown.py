"""Regressions for cooperative shutdown of instrument monitor listeners."""

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PyQt5.QtWidgets import QApplication

from devices.device_listeners import DMMListener, OscilloscopeListener
from screens.connection_screen import ConnectionScreen


class _ContendedTimedLock:
    """A lock that remains owned elsewhere while recording timed waits."""

    def __init__(self):
        self.attempted = threading.Event()
        self._never_acquired = threading.Event()

    def acquire(self, timeout=None):
        self.attempted.set()
        return self._never_acquired.wait(timeout)

    def release(self):
        raise AssertionError("listener must not release a lock it did not acquire")


class DeviceListenerShutdownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QApplication.instance() or QApplication([])

    def _assert_stops_while_waiting_for_lock(self, listener, lock):
        listener.start()
        self.assertTrue(lock.attempted.wait(2.0), "listener never attempted its I/O lock")
        listener.stop()
        self.assertTrue(listener.wait(1000), "listener did not stop after lock wait was interrupted")
        self.assertFalse(listener.isRunning())

    def test_dmm_listener_stops_while_waiting_for_shared_reader_lock(self):
        lock = _ContendedTimedLock()
        listener = DMMListener(object(), io_lock=lock)
        self._assert_stops_while_waiting_for_lock(listener, lock)

    def test_scope_listener_stops_while_waiting_for_shared_visa_lock(self):
        lock = _ContendedTimedLock()
        listener = OscilloscopeListener(object())
        with patch("devices.oscilloscope_connection.OSC_IO_LOCK", lock):
            self._assert_stops_while_waiting_for_lock(listener, lock)

    def test_monitor_probe_temporarily_caps_infinite_visa_timeout(self):
        resource = SimpleNamespace(timeout=None)
        observed_timeouts = []

        def query(_command):
            observed_timeouts.append(resource.timeout)
            return "RIGOL,DM3068,SERIAL,1.0"

        resource.query = query
        response = DMMListener._bounded_idn_query(resource, timeout_ms=3000)

        self.assertEqual(response, "RIGOL,DM3068,SERIAL,1.0")
        self.assertEqual(observed_timeouts, [3000])
        self.assertIsNone(resource.timeout)

    def test_monitor_probe_preserves_shorter_existing_visa_timeout(self):
        resource = SimpleNamespace(timeout=1200, query=lambda _command: "IDN")

        DMMListener._bounded_idn_query(resource, timeout_ms=3000)

        self.assertEqual(resource.timeout, 1200)

    def test_connection_screen_connect_is_not_left_disabled_by_absent_monitor_cleanup(self):
        screen = SimpleNamespace(
            connection_in_progress=False,
            connect_btn=MagicMock(), logout_btn=MagicMock(),
            log_text=SimpleNamespace(clear=MagicMock()),
            detailed_logger=SimpleNamespace(clear=MagicMock()),
            start_actual_connection=MagicMock(), retry_count=0,
        )

        ConnectionScreen.start_connection(screen)

        self.assertTrue(screen.connection_in_progress)
        screen.connect_btn.setEnabled.assert_called_once_with(False)
        screen.start_actual_connection.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
