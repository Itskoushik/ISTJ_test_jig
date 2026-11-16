"""Application close protection while Single/Full Test lifecycle is active."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PyQt5.QtCore import QEvent
from PyQt5.QtWidgets import QApplication, QMainWindow

import main3


class CloseWhileTestActiveTests(unittest.TestCase):
    MESSAGE = "A test is currently running. Complete or abort the test to close the application."

    @classmethod
    def setUpClass(cls):
        cls.qt_app = QApplication.instance() or QApplication([])

    class CloseEvent:
        def type(self):
            return QEvent.Close

        def ignore(self):
            self.ignored = True

        def spontaneous(self):
            return True

    class Worker:
        def __init__(self, running):
            self.running = running

        def isRunning(self):
            return self.running

    def _app(self, screen):
        app = main3.HALApplication.__new__(main3.HALApplication)
        app.main_window = QMainWindow()
        app.current_screen = screen
        app._psu_shutdown_done = False
        app._shutdown_in_progress = False
        app._shutdown_target = None
        app._shutdown_thread = None
        app._test_screens = set()
        app.register_test_screen(screen)
        return app

    def _test_screen(self, name, **attrs):
        module = {
            "SingleTestScreen": "screens.single_test_interface",
            "FullTestScreen": "screens.full_test_screen",
        }[name]
        screen_type = type(name, (), {"__module__": module})
        screen = screen_type()
        for key, value in attrs.items():
            setattr(screen, key, value)
        return screen

    def _attempt_window_close(self, app):
        event = self.CloseEvent()
        with patch.object(main3.QMessageBox, "warning") as warning, \
             patch.object(app, "_begin_application_shutdown") as begin, \
             patch.object(main3, "close_apx") as close_apx:
            handled = app.eventFilter(app.main_window, event)
        self.assertTrue(handled)
        self.assertTrue(event.ignored)
        warning.assert_called_once()
        self.assertEqual(warning.call_args.args[2], self.MESSAGE)
        begin.assert_not_called()
        close_apx.assert_not_called()

    def test_full_and_single_test_close_are_rejected_without_interrupting_worker(self):
        for test_name in ("Full Test", "Single Test"):
            with self.subTest(test=test_name):
                worker = self.Worker(True)
                screen_type = "FullTestScreen" if test_name == "Full Test" else "SingleTestScreen"
                test_screen = self._test_screen(
                    screen_type,
                    test_running=True, _test_lifecycle_active=True,
                    psu_thread=worker,
                )
                app = self._app(test_screen)
                self._attempt_window_close(app)
                self.assertTrue(worker.isRunning())
                self.assertFalse(app._shutdown_in_progress)

    def test_paused_or_operator_popup_waiting_worker_is_active(self):
        for state in ("paused", "operator popup"):
            with self.subTest(state=state):
                worker = self.Worker(True)
                test_screen = self._test_screen(
                    "SingleTestScreen",
                    test_running=True, _test_lifecycle_active=True,
                    psu_thread=worker,
                    _inspection_pause=SimpleNamespace(active=state == "paused"),
                    _popup_busy=state == "operator popup",
                )
                app = self._app(test_screen)
                self._attempt_window_close(app)
                self.assertTrue(worker.isRunning())

    def test_abort_cleanup_is_active_until_abort_worker_finishes(self):
        for screen_type in ("SingleTestScreen", "FullTestScreen"):
            with self.subTest(screen=screen_type):
                worker = self.Worker(True)
                test_screen = self._test_screen(
                    screen_type,
                    test_running=False, _test_lifecycle_active=True,
                    _abort_request_in_progress=True, _abort_worker=worker,
                )
                app = self._app(test_screen)
                self._attempt_window_close(app)
                self.assertTrue(worker.isRunning())

    def test_completed_screen_with_stale_running_flag_allows_shutdown(self):
        test_screen = self._test_screen(
            "SingleTestScreen",
            test_running=True, _test_lifecycle_active=False,
            _startup_preparation_thread=self.Worker(False),
            init_thread=self.Worker(False), psu_thread=self.Worker(False),
            _completion_cleanup_thread=self.Worker(False), _abort_request_in_progress=False,
        )
        app = self._app(test_screen)
        event = self.CloseEvent()
        with patch.object(main3.QMessageBox, "warning") as warning, \
             patch.object(app, "_begin_application_shutdown") as begin:
            handled = app.eventFilter(app.main_window, event)
        self.assertTrue(handled)
        self.assertTrue(event.ignored)
        warning.assert_not_called()
        begin.assert_called_once_with()

    def test_repeated_close_attempts_warn_without_starting_shutdown(self):
        test_screen = self._test_screen(
            "SingleTestScreen",
            _test_lifecycle_active=True,
            psu_thread=self.Worker(True),
        )
        app = self._app(test_screen)
        with patch.object(main3.QMessageBox, "warning") as warning, \
             patch.object(app, "_begin_application_shutdown") as begin, \
             patch.object(app, "_trigger_psu_shutdown") as shutdown:
            events = [self.CloseEvent(), self.CloseEvent()]
            results = [app.eventFilter(app.main_window, event) for event in events]
        self.assertEqual(results, [True, True])
        self.assertTrue(all(event.ignored for event in events))
        self.assertEqual(warning.call_count, 2)
        begin.assert_not_called()
        shutdown.assert_not_called()
        self.assertFalse(app._shutdown_in_progress)

    def test_explicit_quit_is_also_rejected_while_test_is_active(self):
        app = self._app(self._test_screen(
            "SingleTestScreen",
            _test_lifecycle_active=True, psu_thread=self.Worker(True),
        ))
        with patch.object(main3.QMessageBox, "warning") as warning, \
             patch.object(app, "_begin_application_shutdown") as begin, \
             patch.object(QApplication, "quit") as quit_app:
            result = app.quit()
        self.assertIsNone(result)
        warning.assert_called_once()
        begin.assert_not_called()
        quit_app.assert_not_called()

    def test_hidden_active_test_screen_and_worker_do_not_block_other_screen_close(self):
        for screen_type in ("SingleTestScreen", "FullTestScreen"):
            with self.subTest(screen=screen_type):
                hidden = self._test_screen(
                    screen_type, _test_lifecycle_active=True,
                    psu_thread=self.Worker(True),
                )
                app = self._app(hidden)
                app.current_screen = QMainWindow()  # Test Selection or another screen
                app.register_test_screen(hidden)

                event = self.CloseEvent()
                with patch.object(main3.QMessageBox, "warning") as warning, \
                     patch.object(app, "_begin_application_shutdown") as begin:
                    handled = app.eventFilter(app.main_window, event)

                self.assertTrue(handled)
                self.assertTrue(event.ignored)
                warning.assert_not_called()
                begin.assert_called_once_with()

    def test_equipment_self_test_does_not_use_single_full_close_restriction(self):
        equipment_type = type(
            "EquipmentSelfCheckScreen", (),
            {"__module__": "screens.equipment_self_check_screen"},
        )
        equipment = equipment_type()
        equipment._test_lifecycle_active = True
        equipment.worker = self.Worker(True)
        app = self._app(equipment)

        event = self.CloseEvent()
        with patch.object(main3.QMessageBox, "warning") as warning, \
             patch.object(app, "_begin_application_shutdown") as begin:
            handled = app.eventFilter(app.main_window, event)

        self.assertTrue(handled)
        warning.assert_not_called()
        begin.assert_called_once_with()

    def test_aborted_test_cleanup_complete_allows_close_despite_retained_workers(self):
        for screen_type in ("SingleTestScreen", "FullTestScreen"):
            with self.subTest(screen=screen_type):
                screen = self._test_screen(
                    screen_type,
                    test_running=False, _test_lifecycle_active=False,
                    _abort_request_in_progress=False,
                    _abort_worker=self.Worker(False),
                    psu_thread=self.Worker(False),
                )
                app = self._app(screen)
                event = self.CloseEvent()
                with patch.object(main3.QMessageBox, "warning") as warning, \
                     patch.object(app, "_begin_application_shutdown") as begin:
                    app.eventFilter(app.main_window, event)
                warning.assert_not_called()
                begin.assert_called_once_with()

    def test_normal_completion_allows_close_for_single_and_full_test(self):
        for screen_type in ("SingleTestScreen", "FullTestScreen"):
            with self.subTest(screen=screen_type):
                screen = self._test_screen(
                    screen_type,
                    test_running=False, _test_lifecycle_active=False,
                    _completion_cleanup_thread=self.Worker(False),
                    _abort_worker=self.Worker(False),
                )
                app = self._app(screen)
                event = self.CloseEvent()
                with patch.object(main3.QMessageBox, "warning") as warning, \
                     patch.object(app, "_begin_application_shutdown") as begin:
                    app.eventFilter(app.main_window, event)
                warning.assert_not_called()
                begin.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
