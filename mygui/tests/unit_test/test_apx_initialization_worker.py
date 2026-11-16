"""APx startup stays on existing test workers and gates test launch on success."""

import threading
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import MethodType, SimpleNamespace
from unittest.mock import MagicMock, patch

from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QApplication

from screens import full_test_screen, single_test_interface
from tests import box_init


class _Signal:
    def connect(self, _slot):
        pass


class _AutomationWorker:
    def __init__(self, _screen):
        self.finished = _Signal()

    def start(self):
        pass


class ApxInitializationWorkerTests(unittest.TestCase):
    SCREEN_MODULES = (
        (full_test_screen, full_test_screen.FullTestScreen),
        (single_test_interface, single_test_interface.SingleTestScreen),
    )

    def _screen_for_initialization(self, screen_type, abort_event=None):
        screen = SimpleNamespace(
            inspection_checkpoint=MagicMock(),
            is_junction_box_mode=MagicMock(return_value=False),
            check_abort=MagicMock(),
            abort_event=abort_event or threading.Event(),
            psu_thread=None,
        )
        screen.run_initialization = MethodType(screen_type.run_initialization, screen)
        return screen

    def test_station_box_initialization_runs_on_existing_worker_for_both_screens(self):
        for module, screen_type in self.SCREEN_MODULES:
            with self.subTest(screen=screen_type.__name__):
                entered_threads = []
                screen = self._screen_for_initialization(screen_type)
                worker = module.InitializationThread(screen)
                errors = []
                worker.failed.connect(errors.append)
                with patch.object(module, "PSUAutomationThread", _AutomationWorker), \
                     patch.object(module.box_init, "run_init_sb", lambda _screen: entered_threads.append(
                         threading.get_ident()
                     )):
                    worker.start()
                    self.assertTrue(worker.wait(2000))

                self.assertEqual(errors, [])
                self.assertEqual(len(entered_threads), 1)
                self.assertNotEqual(entered_threads[0], threading.get_ident())

    def test_delayed_apx_setup_does_not_block_gui_event_processing(self):
        app = QApplication.instance() or QApplication([])
        for module, screen_type in self.SCREEN_MODULES:
            with self.subTest(screen=screen_type.__name__):
                entered = threading.Event()
                release = threading.Event()
                screen = self._screen_for_initialization(screen_type)
                worker = module.InitializationThread(screen)

                def delayed_apx_setup(_screen):
                    entered.set()
                    release.wait(3)

                with patch.object(module, "PSUAutomationThread", _AutomationWorker), \
                     patch.object(module.box_init, "run_init_sb", side_effect=delayed_apx_setup):
                    worker.start()
                    self.assertTrue(entered.wait(2))
                    gui_callback = []
                    QTimer.singleShot(0, lambda: gui_callback.append(True))
                    app.processEvents()
                    self.assertEqual(gui_callback, [True])
                    release.set()
                    self.assertTrue(worker.wait(2000))

    def test_apx_configuration_failure_stops_station_box_presteps(self):
        logs = []
        screen = SimpleNamespace(
            log_signal=SimpleNamespace(emit=lambda *args: logs.append(args)),
            operator_event=SimpleNamespace(clear=lambda: None, wait=lambda: None),
            show_popup_signal=SimpleNamespace(emit=MagicMock()),
            check_abort=MagicMock(),
            worker_channel_1=MagicMock(),
            psu_inst=None,
            rm=None,
        )
        terminal = StringIO()
        with patch.object(box_init.time, "sleep"), \
             patch.object(box_init.STM32RelayController, "send_with_retry", return_value=True), \
             patch.object(box_init, "configure_apx", return_value=False) as configure, \
             patch.object(box_init, "set_ch1_ch2_scale_10v"), redirect_stdout(terminal):
            with self.assertRaisesRegex(RuntimeError, "APx station-box initialization failed"):
                box_init.run_init_sb(screen)

        configure.assert_called_once_with(screen)
        screen.worker_channel_1.assert_not_called()
        self.assertNotIn(("APx Initializing", False), logs)
        self.assertRegex(terminal.getvalue(), r"\[\d{2}:\d{2}:\d{2}\] APx Initializing")

    def test_station_box_initialization_defers_ch1_to_psu_automation_worker(self):
        screen = SimpleNamespace(
            log_signal=SimpleNamespace(emit=MagicMock()),
            operator_event=SimpleNamespace(clear=MagicMock(), wait=MagicMock()),
            show_popup_signal=SimpleNamespace(emit=MagicMock()),
            check_abort=MagicMock(), worker_channel_1=MagicMock(),
            psu_inst=object(), rm=object(), start_device_monitoring=MagicMock(),
        )
        with patch.object(box_init.time, "sleep"), \
             patch.object(box_init.STM32RelayController, "send_with_retry", return_value=True), \
             patch.object(box_init, "configure_apx", return_value=True), \
             patch.object(box_init, "set_ch1_ch2_scale_10v"):
            box_init.run_init_sb(screen)
        screen.worker_channel_1.assert_not_called()
        screen.start_device_monitoring.assert_not_called()

    def test_initialization_worker_exception_is_reported_without_starting_psu_worker(self):
        for module, _screen_type in self.SCREEN_MODULES:
            with self.subTest(screen=module.__name__):
                screen = SimpleNamespace(
                    run_initialization=MagicMock(side_effect=RuntimeError("mock APx failure")),
                    abort_event=threading.Event(),
                )
                worker = module.InitializationThread(screen)
                failures = []
                worker.failed.connect(failures.append)
                output = StringIO()
                with redirect_stdout(output):
                    worker.start()
                    self.assertTrue(worker.wait(2000))
                app = QApplication.instance() or QApplication([])
                app.processEvents()
                self.assertEqual(failures, ["RuntimeError: mock APx failure"])
                self.assertIn("mock APx failure", output.getvalue())
                self.assertIn("Traceback", output.getvalue())

    def test_duplicate_initialization_launch_is_ignored(self):
        for module, screen_type in self.SCREEN_MODULES:
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(
                    init_thread=SimpleNamespace(isRunning=lambda: True),
                )
                with patch.object(module, "InitializationThread") as worker_factory:
                    screen_type._launch_initialization_timed(screen)
                worker_factory.assert_not_called()

    def test_apx_generator_api_calls_from_workers_are_serialized(self):
        entered = threading.Event()
        release = threading.Event()
        active = 0
        maximum_active = 0
        state_lock = threading.Lock()

        class Generator:
            AutoOn = False

            def __init__(self):
                self._on = False

            @property
            def On(self):
                nonlocal active, maximum_active
                with state_lock:
                    active += 1
                    maximum_active = max(maximum_active, active)
                try:
                    return self._on
                finally:
                    with state_lock:
                        active -= 1

            @On.setter
            def On(self, value):
                nonlocal active, maximum_active
                with state_lock:
                    active += 1
                    maximum_active = max(maximum_active, active)
                try:
                    if value:
                        entered.set()
                        release.wait(2)
                    self._on = value
                finally:
                    with state_lock:
                        active -= 1

        generator = Generator()
        fake_apx = SimpleNamespace(
            Version=SimpleNamespace(SoftwareVersion="test"), IsDemoMode=False,
            BenchMode=SimpleNamespace(Generator=generator),
        )
        errors = []

        def issue(state):
            try:
                from devices.apx_analyzer import generator_control
                generator_control(None, state=state)
            except Exception as exc:
                errors.append(exc)

        with patch("devices.apx_analyzer.apx", fake_apx):
            first = threading.Thread(target=issue, args=("on",))
            second = threading.Thread(target=issue, args=("off",))
            first.start()
            self.assertTrue(entered.wait(2))
            second.start()
            release.set()
            first.join(2)
            second.join(2)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(maximum_active, 1)


if __name__ == "__main__":
    unittest.main()
