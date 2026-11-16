import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import unittest
import time
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

from PyQt5.QtWidgets import QApplication, QMainWindow, QPushButton

from devices.device_types import DeviceType
from main3 import HALApplication
from screens.equipment_self_check_screen import _EquipmentLeaveCleanupThread
from screens.test_selection_screen import TestSelectionScreen


class EquipmentReturnResponsivenessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QApplication.instance() or QApplication([])

    def test_navigation_paints_cached_selection_before_hiding_equipment(self):
        order = []

        class Window(QMainWindow):
            def __init__(self, name):
                super().__init__()
                self.name = name

            def show(self):
                order.append((self.name, "show"))
                super().show()

            def repaint(self, *args):
                order.append((self.name, "paint"))
                super().repaint(*args)

            def hide(self):
                order.append((self.name, "hide"))
                super().hide()

        equipment = Window("equipment")
        selection = Window("selection")
        equipment.show()
        state = SimpleNamespace(
            current_screen=equipment,
            main_window=None,
            _navigation_in_progress=False,
            _navigation_screens=set((equipment, selection)),
        )

        self.assertTrue(HALApplication._navigate_screen(state, equipment, selection))
        self.assertLess(order.index(("selection", "paint")), order.index(("equipment", "hide")))
        self.assertIs(state.current_screen, selection)
        self.assertTrue(selection.isVisible())
        self.assertFalse(equipment.isVisible())
        equipment.close()
        selection.close()

    def test_navigation_diagnostics_measure_selection_paint_before_source_hide(self):
        class EquipmentSelfCheckScreen(QMainWindow):
            pass

        class TestSelectionScreen(QMainWindow):
            pass

        equipment = EquipmentSelfCheckScreen()
        equipment._nav_started_at = time.perf_counter()
        selection = TestSelectionScreen()
        equipment.show()
        state = SimpleNamespace(
            current_screen=equipment, main_window=None,
            _navigation_in_progress=False,
            _navigation_screens=set((equipment, selection)),
        )
        output = StringIO()
        try:
            with redirect_stdout(output):
                self.assertTrue(HALApplication._navigate_screen(state, equipment, selection))
            diagnostics = output.getvalue().splitlines()
            paint_line = next(line for line in diagnostics if "first paint completed" in line)
            hidden_line = next(line for line in diagnostics if "Equipment Self Test hidden" in line)
            self.assertIn("elapsed_ms=", paint_line)
            self.assertIn("elapsed_ms=", hidden_line)
            print("\n".join(diagnostics))
        finally:
            equipment.close()
            selection.close()

    def test_leave_cleanup_waits_off_gui_thread_and_releases_listeners(self):
        refresh = SimpleNamespace(wait=MagicMock(return_value=True))
        psu_listener = SimpleNamespace(
            device_type=DeviceType.PSU, stop=MagicMock(), wait=MagicMock(return_value=True),
        )
        mcu_listener = SimpleNamespace(
            device_type=DeviceType.MCU, stop=MagicMock(), wait=MagicMock(return_value=True),
        )
        dmm_listener = SimpleNamespace(
            device_type=DeviceType.DMM, stop=MagicMock(), wait=MagicMock(return_value=True),
            pause=MagicMock(return_value=True),
        )
        def remove_listener(dtype):
            monitor._listeners = [lst for lst in monitor._listeners if lst.device_type != dtype]
            return True

        monitor = SimpleNamespace(
            _listeners=[psu_listener, mcu_listener, dmm_listener],
            _invoke_timer_owner=MagicMock(return_value=True),
            _remove_dead_listener=MagicMock(side_effect=remove_listener),
        )
        thread = _EquipmentLeaveCleanupThread(refresh, monitor, [], time.perf_counter())
        results = []
        thread.completed.connect(lambda ok, detail, _thread: results.append((ok, detail)))

        thread.run()

        refresh.wait.assert_called_once_with(10000)
        monitor._invoke_timer_owner.assert_called_once_with("_stop_reconnect_timer_on_owner")
        monitor._remove_dead_listener.assert_has_calls([
            call(DeviceType.PSU), call(DeviceType.MCU),
        ])
        dmm_listener.pause.assert_called_once_with(timeout=5.0)
        self.assertEqual(results, [(True, "")])

    def test_cleanup_timeout_is_reported_as_failure(self):
        refresh = SimpleNamespace(wait=MagicMock(return_value=False))
        results = []
        thread = _EquipmentLeaveCleanupThread(refresh, None, [], time.perf_counter())
        thread.completed.connect(lambda ok, detail, _thread: results.append((ok, detail)))

        thread.run()

        self.assertFalse(results[0][0])
        self.assertIn("Self Test refresh worker did not stop", results[0][1])

    def test_test_selection_hardware_actions_stay_locked_until_cleanup_finishes(self):
        selection = TestSelectionScreen()
        try:
            self.assertFalse(hasattr(selection, "retry_hardware_cleanup_btn"))
            self.assertFalse(hasattr(selection, "hardware_cleanup_retry_requested"))
            selection.set_hardware_coordination_locked(True)
            for button in (
                selection.disconnect_btn, selection.full_test_btn,
                selection.unit_test_btn, selection.equipment_self_test_btn,
            ):
                self.assertFalse(button.isEnabled())
            selection.set_hardware_coordination_locked(False)
            for button in (
                selection.disconnect_btn, selection.full_test_btn,
                selection.unit_test_btn, selection.equipment_self_test_btn,
            ):
                self.assertTrue(button.isEnabled())
            self.assertFalse(any(
                isinstance(widget, QPushButton)
                and "Retry Hardware Cleanup" in widget.text()
                for widget in selection.findChildren(QPushButton)
            ))
        finally:
            selection.close()

    def test_cleanup_failure_keeps_controls_locked_and_schedules_automatic_retry(self):
        from screens.equipment_self_check_screen import EquipmentSelfCheckScreen

        selection = SimpleNamespace(set_hardware_coordination_locked=MagicMock())
        cleanup_thread = object()
        screen = SimpleNamespace(
            _leave_cleanup_thread=cleanup_thread,
            _leave_selection_screen=selection,
            logger=SimpleNamespace(log=MagicMock()),
            _nav_stage=MagicMock(),
            _nav_cleanup_done=True,
            _leave_cleanup_retry_attempt=0,
            _leave_cleanup_failure_notified=False,
            _retry_leave_cleanup_automatically=MagicMock(),
        )
        scheduled = []
        with patch("screens.equipment_self_check_screen.QMessageBox.warning"), \
                patch("screens.equipment_self_check_screen.QTimer.singleShot",
                      side_effect=lambda delay, callback: scheduled.append((delay, callback))):
            EquipmentSelfCheckScreen._on_leave_cleanup_completed(
                screen, False, "listener timeout", cleanup_thread,
            )

        selection.set_hardware_coordination_locked.assert_not_called()
        self.assertFalse(screen._nav_cleanup_done)
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0][0], 1000)
        self.assertFalse(hasattr(selection, "retry_hardware_cleanup_btn"))
        scheduled[0][1]()
        screen._retry_leave_cleanup_automatically.assert_called_once_with()

        screen._leave_cleanup_thread = None
        screen._perform_leave_cleanup = MagicMock()
        EquipmentSelfCheckScreen._retry_leave_cleanup_automatically(screen)
        screen._perform_leave_cleanup.assert_called_once_with(selection_screen=selection)

    def test_successful_automatic_cleanup_unlocks_controls_without_retry_ui(self):
        from screens.equipment_self_check_screen import EquipmentSelfCheckScreen

        selection = SimpleNamespace(set_hardware_coordination_locked=MagicMock())
        screen = SimpleNamespace(
            _leave_cleanup_thread=object(), _leave_selection_screen=selection,
            logger=SimpleNamespace(log=MagicMock()), _nav_stage=MagicMock(),
            _nav_cleanup_done=True, _leave_cleanup_retry_attempt=3,
            _leave_cleanup_failure_notified=True,
        )
        EquipmentSelfCheckScreen._on_leave_cleanup_completed(screen, True, "", screen._leave_cleanup_thread)
        selection.set_hardware_coordination_locked.assert_called_once_with(False)
        self.assertEqual(screen._leave_cleanup_retry_attempt, 0)
        self.assertFalse(screen._leave_cleanup_failure_notified)

    def test_equipment_return_reuses_cached_selection_then_starts_cleanup(self):
        order = []
        selection = SimpleNamespace(
            set_hardware_coordination_locked=MagicMock(
                side_effect=lambda locked: order.append(("lock", locked)),
            ),
        )
        equipment = SimpleNamespace(
            _nav_stage=MagicMock(), _perform_leave_cleanup=MagicMock(),
        )
        app = SimpleNamespace(
            current_screen=equipment,
            _test_selection_screen=selection,
            show_test_selection=MagicMock(
                side_effect=lambda **_kwargs: order.append(("navigate",)) or True,
            ),
        )
        equipment._perform_leave_cleanup.side_effect = lambda **_kwargs: order.append(("cleanup",))

        HALApplication._on_equipment_self_check_return(app, equipment)

        selection.set_hardware_coordination_locked.assert_called_once_with(True)
        app.show_test_selection.assert_called_once_with(source_screen=equipment)
        equipment._perform_leave_cleanup.assert_called_once_with(selection_screen=selection)
        self.assertEqual(order, [("lock", True), ("navigate",), ("cleanup",)])

    def test_navigation_exception_still_shows_cached_selection_and_starts_cleanup(self):
        equipment = QMainWindow()
        equipment._nav_started_at = time.perf_counter()
        equipment._perform_leave_cleanup = MagicMock()
        selection = QMainWindow()
        selection.set_hardware_coordination_locked = MagicMock()
        state = SimpleNamespace(
            current_screen=equipment, main_window=None,
            _navigation_in_progress=False,
            _navigation_screens=set((equipment, selection)),
            _test_selection_screen=selection,
            show_test_selection=MagicMock(side_effect=RuntimeError("navigation callback failure")),
        )
        equipment.show()
        try:
            HALApplication._on_equipment_self_check_return(state, equipment)
            self.assertIs(state.current_screen, selection)
            self.assertTrue(selection.isVisible())
            self.assertFalse(equipment.isVisible())
            selection.set_hardware_coordination_locked.assert_called_once_with(True)
            equipment._perform_leave_cleanup.assert_called_once_with(selection_screen=selection)
        finally:
            equipment.close()
            selection.close()

    def test_refresh_worker_finishes_before_listener_handles_are_released(self):
        order = []
        refresh = SimpleNamespace(wait=MagicMock(side_effect=lambda _ms: order.append("refresh") or True))
        monitor = SimpleNamespace(
            _listeners=[],
            _invoke_timer_owner=MagicMock(side_effect=lambda _slot: order.append("timer") or True),
            _remove_dead_listener=MagicMock(side_effect=lambda dtype: order.append(dtype) or True),
        )
        thread = _EquipmentLeaveCleanupThread(refresh, monitor, [], time.perf_counter())
        thread.run()

        self.assertEqual(order, ["refresh", "timer", DeviceType.PSU, DeviceType.MCU])


if __name__ == "__main__":
    unittest.main()
