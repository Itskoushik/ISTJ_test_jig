"""Hardware-free regressions for asynchronous active-test window closing."""

import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QCoreApplication, QThread

from screens import full_test_screen, single_test_interface
from screens.equipment_self_check_screen import EquipmentSelfCheckScreen

FullAbortWaitThread = full_test_screen.AbortWaitThread
FullTestScreen = full_test_screen.FullTestScreen
SingleAbortWaitThread = single_test_interface.AbortWaitThread
SingleTestScreen = single_test_interface.SingleTestScreen


class _BlockedWorker(QThread):
    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def run(self):
        self.entered.set()
        self.release.wait()


class CloseLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def test_active_close_returns_to_event_loop_without_hardware_or_wait_calls(self):
        class Event:
            ignored = False

            def ignore(self):
                self.ignored = True

            def accept(self):
                self.fail("active close must not be accepted immediately")

        for screen_type in (SingleTestScreen, FullTestScreen):
            with self.subTest(screen=screen_type.__name__):
                requested = []
                screen = SimpleNamespace(
                    _safe_to_close=False,
                    test_running=True,
                    _has_active_background_workers=MagicMock(return_value=True),
                    _abort_request_in_progress=False,
                    _close_cleanup_failed=False,
                    _begin_pending_exit=lambda action: requested.append(action),
                )
                event = Event()
                screen_type.closeEvent(screen, event)
                self.assertTrue(event.ignored)
                self.assertEqual(requested, ["close"])

    def test_abort_waits_for_initialization_off_gui_thread_then_finishes(self):
        for wait_thread_type in (SingleAbortWaitThread, FullAbortWaitThread):
            with self.subTest(wait_thread=wait_thread_type.__module__):
                worker = _BlockedWorker()
                worker.start()
                self.assertTrue(worker.entered.wait(1))
                stopped = threading.Event()
                result = []
                screen = SimpleNamespace(
                    init_thread=worker,
                    psu_thread=None,
                    stop_voltage_monitoring=MagicMock(),
                    device_listeners=[],
                    _reconnect_lock=threading.Lock(),
                )
                coordinator = wait_thread_type(screen)
                coordinator.workers_stopped.connect(
                    lambda success, error: (result.append((success, error)), stopped.set())
                )
                coordinator.start()

                # The coordinator remains busy while the test thread is
                # blocked, but the caller returns immediately and can continue
                # servicing the Qt event loop.
                self.assertFalse(coordinator.wait(30))
                self.assertTrue(worker.isRunning())
                worker.release.set()
                self.assertTrue(coordinator.wait(2000))
                deadline = time.monotonic() + 1
                while not stopped.is_set() and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.005)
                self.assertTrue(stopped.is_set())
                self.assertEqual(result, [(True, "")])
                screen.stop_voltage_monitoring.assert_called_once_with(wait_for_exit=True)

    def test_close_and_abort_paths_never_terminate_threads(self):
        for module_path in (
            "screens/single_test_interface.py",
            "screens/full_test_screen.py",
        ):
            with self.subTest(module=module_path):
                with open(module_path, encoding="utf-8") as source_file:
                    source = source_file.read()
                self.assertNotIn(".terminate()", source)

    def test_equipment_close_event_never_emits_back_navigation(self):
        class Event:
            ignored = False
            accepted = False

            def ignore(self):
                self.ignored = True

            def accept(self):
                self.accepted = True

        emitted = MagicMock()
        screen = SimpleNamespace(
            _safe_to_close=False,
            _has_running_self_test=MagicMock(return_value=False),
            return_to_test_selection=SimpleNamespace(emit=emitted),
        )
        event = Event()
        EquipmentSelfCheckScreen.closeEvent(screen, event)
        self.assertTrue(event.ignored)
        self.assertFalse(event.accepted)
        emitted.assert_not_called()

    def test_equipment_back_button_still_emits_return_navigation(self):
        emitted = MagicMock()
        screen = SimpleNamespace(
            _has_running_self_test=MagicMock(return_value=False),
            logger=SimpleNamespace(log=MagicMock()),
            _leave_requested=False,
            return_to_test_selection=SimpleNamespace(emit=emitted),
        )
        self.assertTrue(EquipmentSelfCheckScreen.on_back_clicked(screen))
        screen.logger.log.assert_called_once()
        emitted.assert_called_once_with()

    def test_repeated_close_requests_start_only_one_abort_coordinator(self):
        class Signal:
            def connect(self, _slot):
                pass

        class WaitThread:
            instances = []

            def __init__(self, _screen):
                self.workers_stopped = Signal()
                self.start_count = 0
                self.instances.append(self)

            def start(self):
                self.start_count += 1

        for screen_type, module in (
            (SingleTestScreen, single_test_interface),
            (FullTestScreen, full_test_screen),
        ):
            with self.subTest(screen=screen_type.__name__):
                WaitThread.instances.clear()
                screen = SimpleNamespace(
                    _safe_to_close=False,
                    _exit_pending=False,
                    _abort_request_in_progress=False,
                    _exit_cleanup_started=False,
                    _exit_finalizer_started=False,
                    _exit_waiting_for_abort=False,
                    abort_event=threading.Event(),
                    _abort_pending_event=threading.Event(),
                    operator_event=threading.Event(),
                    _psu_ready_event=threading.Event(),
                    _reconnect_event=threading.Event(),
                    _psu_shutdown_in_progress=False,
                    _reconnect_generation=0,
                    start_btn=MagicMock(), abort_btn=MagicMock(), back_btn=MagicMock(),
                    log_signal=SimpleNamespace(emit=MagicMock()),
                    _popup_queue_lock=threading.Lock(), _popup_queue=[],
                    _force_close_all_dialogs=MagicMock(),
                    _on_abort_workers_stopped=MagicMock(),
                )
                with patch.object(module, "AbortWaitThread", WaitThread):
                    screen_type._begin_pending_exit(screen, "close")
                    screen_type._begin_pending_exit(screen, "close")
                self.assertEqual(len(WaitThread.instances), 1)
                self.assertEqual(WaitThread.instances[0].start_count, 1)
                self.assertTrue(screen.abort_event.is_set())

    def test_close_or_back_during_completion_waits_for_completion_owner(self):
        class Signal:
            def connect(self, _slot):
                pass

        class WaitThread:
            instances = []

            def __init__(self, _screen):
                self.workers_stopped = Signal()
                self.start_count = 0
                self.instances.append(self)

            def start(self):
                self.start_count += 1

        for screen_type, module in (
            (SingleTestScreen, single_test_interface),
            (FullTestScreen, full_test_screen),
        ):
            for action in ("close", "back"):
                with self.subTest(screen=screen_type.__name__, action=action):
                    WaitThread.instances.clear()
                    screen = SimpleNamespace(
                        _safe_to_close=False, _exit_pending=False,
                        _completion_cleanup_thread=SimpleNamespace(isRunning=lambda: True),
                        _abort_request_in_progress=False, _exit_cleanup_started=False,
                        _exit_finalizer_started=False, _exit_waiting_for_abort=False,
                        abort_event=threading.Event(), _abort_pending_event=threading.Event(),
                        operator_event=threading.Event(), _psu_ready_event=threading.Event(),
                        _reconnect_event=threading.Event(), _psu_shutdown_in_progress=False,
                        _reconnect_generation=0, start_btn=MagicMock(), abort_btn=MagicMock(),
                        back_btn=MagicMock(), log_signal=SimpleNamespace(emit=MagicMock()),
                        _popup_queue_lock=threading.Lock(), _popup_queue=[],
                        _force_close_all_dialogs=MagicMock(), _on_abort_workers_stopped=MagicMock(),
                    )
                    with patch.object(module, "AbortWaitThread", WaitThread), \
                         patch.object(module, "AbortWorkerThread") as abort_worker:
                        screen_type._begin_pending_exit(screen, action)
                    self.assertTrue(screen._exit_waiting_for_completion)
                    self.assertEqual(len(WaitThread.instances), 1)
                    self.assertEqual(WaitThread.instances[0].start_count, 1)
                    abort_worker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
