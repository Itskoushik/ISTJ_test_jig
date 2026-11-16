"""Qt thread-affinity regression for reconnect notifications."""

import os
import threading
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QObject, QThread, pyqtSignal, pyqtSlot
from PyQt5.QtWidgets import QApplication

from screens import full_test_screen, single_test_interface


class _SignalSource(QObject):
    notify = pyqtSignal()


class _Receiver(QObject):
    def __init__(self):
        super().__init__()
        self.called_on_owner_thread = []

    @pyqtSlot()
    def receive(self):
        self.called_on_owner_thread.append(QThread.currentThread() == self.thread())


class ReconnectGuiDispatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_cross_thread_qt_signal_queues_to_receiver_thread(self):
        source = _SignalSource()
        receiver = _Receiver()
        source.notify.connect(receiver.receive)

        emitter = threading.Thread(target=source.notify.emit, name="mock-PSU-reconnect")
        emitter.start()
        emitter.join(timeout=2)
        self.assertFalse(emitter.is_alive())

        deadline = time.monotonic() + 1
        while not receiver.called_on_owner_thread and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertEqual(receiver.called_on_owner_thread, [True])

    def test_both_test_screens_route_reconnect_gui_work_through_signals(self):
        for module in (full_test_screen, single_test_interface):
            source = Path(module.__file__).read_text(encoding="utf-8")
            with self.subTest(screen=module.__name__):
                self.assertIn("_psu_disconnect_toast_signal = pyqtSignal()", source)
                self.assertIn("_psu_reconnect_failed_signal = pyqtSignal()", source)
                self.assertIn("self._psu_disconnect_toast_signal.connect(self._show_psu_disconnect_toast)", source)
                self.assertIn("self._psu_reconnect_failed_signal.connect(self._show_psu_failed_dialog)", source)
                if module is single_test_interface:
                    self.assertIn("self._psu_disconnect_toast_signal.emit()", source)
                    # Single Test presents reconnect failures through its
                    # Retry/Abort popup queue. That queue is dispatched to
                    # the GUI thread by this Qt signal; it does not use the
                    # Full Test terminal-failure signal.
                    self.assertIn("self._trigger_queue_signal.connect(self._process_popup_queue)", source)
                    self.assertIn("self._trigger_queue_signal.emit()", source)
                    self.assertIn("def _queue_popup(", source)
                    self.assertIn("def _background_reconnect_exclusive", source)
                else:
                    self.assertIn("self._psu_disconnect_toast_signal.emit()", source)
                    self.assertIn("self._psu_reconnect_failed_signal.emit()", source)


if __name__ == "__main__":
    unittest.main()
