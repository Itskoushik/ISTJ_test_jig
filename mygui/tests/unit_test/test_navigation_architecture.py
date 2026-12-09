"""Regression coverage for explicit top-level screen transitions."""

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import unittest
import weakref
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PyQt5.QtCore import pyqtSignal
from PyQt5.QtWidgets import QApplication, QMainWindow, QPushButton

import main3
from core.navigation import navigate_screen
from screens.station_box import StationBoxUI
from screens.junction_box import JunctionBoxUI


class NavigationArchitectureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QApplication.instance() or QApplication([])

    def _window(self):
        window = QMainWindow()
        window.show()
        self.qt_app.processEvents()
        self.addCleanup(window.close)
        self.addCleanup(self.qt_app.processEvents)
        return window

    def test_test_selection_does_not_create_or_start_device_monitor(self):
        from devices.instrument_registry import InstrumentRegistry

        selection = self._window()
        registry = InstrumentRegistry()
        worker = SimpleNamespace()
        app = SimpleNamespace(
            _application_exit_requested=False,
            current_screen=selection,
            _test_selection_screen=selection,
            _connection_screen=SimpleNamespace(worker=worker),
            _active_monitor=None,
            _navigation_in_progress=False,
            _navigation_screens=weakref.WeakSet((selection,)),
            instrument_registry=registry,
        )

        with patch.object(main3.HALApplication, "_navigate_screen", return_value=True):
            self.assertTrue(main3.HALApplication.show_test_selection(app, selection))

        self.assertIsNone(selection.device_monitor)
        self.assertIs(selection.instrument_registry, registry)

    def test_test_selection_reuses_running_monitor_without_restarting_listeners(self):
        from devices.instrument_registry import InstrumentRegistry

        selection = self._window()
        registry = InstrumentRegistry()
        worker = SimpleNamespace()
        monitor = SimpleNamespace(
            registry=registry, _monitoring_active=True,
            start_all=MagicMock(return_value=True),
        )
        app = SimpleNamespace(
            _application_exit_requested=False,
            current_screen=selection,
            _test_selection_screen=selection,
            _connection_screen=SimpleNamespace(worker=worker),
            _active_monitor=monitor,
            _navigation_in_progress=False,
            _navigation_screens=weakref.WeakSet((selection,)),
            instrument_registry=registry,
        )

        with patch.object(main3.HALApplication, "_navigate_screen", return_value=True):
            self.assertTrue(main3.HALApplication.show_test_selection(app, selection))

        monitor.start_all.assert_not_called()

    def test_precheck_return_does_not_wait_for_or_stop_device_monitor(self):
        from devices.instrument_registry import InstrumentRegistry

        class Signal:
            def connect(self, callback, *_args):
                self.callback = callback
            def disconnect(self, callback):
                if getattr(self, "callback", None) is callback:
                    self.callback = None

        registry = InstrumentRegistry()
        handle = object()
        registry.publish("dmm", handle, resource_name="DMM")
        worker = SimpleNamespace(dmm_connection=handle)
        monitor = SimpleNamespace(
            registry=registry,
            _worker=worker,
            shutdown_completed=Signal(),
            shutdown_pending=False,
            stop_all=MagicMock(),
        )
        source = SimpleNamespace(_startup_precheck_failure_return=True)
        connection = SimpleNamespace(clear_connection_logs=MagicMock())
        app = SimpleNamespace(
            _application_exit_requested=False,
            _disconnect_return_pending=False,
            _active_monitor=monitor,
            _precheck_return_pending=False,
            logged_in_name="operator",
            logged_in_emp_id="123",
            _connection_screen=connection,
            show_connection=MagicMock(),
        )

        main3.HALApplication.on_disconnect_return(app, source)

        monitor.stop_all.assert_not_called()
        app.show_connection.assert_called_once_with("operator", "123", source_screen=source)
        connection.clear_connection_logs.assert_called_once_with()
        self.assertIs(registry.get("dmm").handle, handle)
        self.assertIs(worker.dmm_connection, handle)
        self.assertFalse(source._startup_precheck_failure_return)

    def test_precheck_return_works_when_no_device_monitor_exists(self):
        source = SimpleNamespace(_startup_precheck_failure_return=True)
        connection = SimpleNamespace(
            clear_connection_logs=MagicMock(),
        )
        app = SimpleNamespace(
            _application_exit_requested=False,
            _disconnect_return_pending=False,
            _active_monitor=None,
            logged_in_name="operator",
            logged_in_emp_id="123",
            _connection_screen=None,
            show_connection=MagicMock(),
        )
        app.show_connection.side_effect = lambda *_args, **_kwargs: setattr(
            app, "_connection_screen", connection,
        )
        main3.HALApplication.on_disconnect_return(app, source)

        app.show_connection.assert_called_once_with("operator", "123", source_screen=source)
        connection.clear_connection_logs.assert_called_once_with()

    def test_single_and_full_dmm_binding_uses_registry_without_monitor(self):
        from screens.single_test_interface import SingleTestScreen
        from screens.full_test_screen import FullTestScreen
        from devices.instrument_registry import InstrumentRegistry

        registry = InstrumentRegistry()
        for screen_type in (SingleTestScreen, FullTestScreen):
            screen = SimpleNamespace(instrument_registry=registry)
            with self.subTest(screen=screen_type.__name__), \
                    patch("core.dmm_reader.bind_instrument_registry") as bind, \
                    patch("PyQt5.QtWidgets.QApplication.instance", side_effect=AssertionError(
                        "test screen must not inspect or require DeviceMonitor")):
                screen_type._bind_dmm_session_owner(screen)
                bind.assert_called_once_with(registry)

    def test_application_transition_hides_exact_source_and_all_stale_windows(self):
        full_test = self._window()
        stale_single = self._window()
        selection = QMainWindow()
        state = SimpleNamespace(
            current_screen=full_test,
            main_window=None,
            _navigation_in_progress=False,
            _navigation_screens=weakref.WeakSet((full_test, stale_single, selection)),
        )

        self.assertTrue(main3.HALApplication._navigate_screen(state, full_test, selection))
        self.qt_app.processEvents()

        self.assertIs(state.current_screen, selection)
        self.assertTrue(selection.isVisible())
        self.assertFalse(full_test.isVisible())
        self.assertFalse(stale_single.isVisible())

    def test_navigation_failure_restores_visible_source_and_active_screen(self):
        class BrokenDestination(QMainWindow):
            def show(self):
                raise RuntimeError("destination show failed")

        source = self._window()
        destination = BrokenDestination()
        state = SimpleNamespace(
            current_screen=source,
            main_window=None,
            _navigation_in_progress=False,
            _navigation_screens=weakref.WeakSet((source, destination)),
        )

        self.assertFalse(main3.HALApplication._navigate_screen(state, source, destination))
        self.qt_app.processEvents()
        self.assertIs(state.current_screen, source)
        self.assertTrue(source.isVisible())
        self.assertFalse(destination.isVisible())

    def test_single_back_uses_test_selection_when_originating_parent_was_deleted(self):
        from screens.single_test_interface import SingleTestScreen

        class SingleRouteWindow(QMainWindow):
            return_to_test_selection = pyqtSignal()

        single = SingleRouteWindow()
        single._exit_pending = True
        single._exit_action = "back"
        single._exit_navigation_emitted = False
        single._exit_cleanup_started = False
        single._exit_finalizer_started = False
        single._exit_waiting_for_abort = False
        single._exit_waiting_for_completion = False
        single._close_cleanup_failed = False
        single._abort_request_in_progress = True
        single.previous_screen = None
        app = SimpleNamespace(current_screen=single, show_test_selection=MagicMock())
        with patch("screens.single_test_interface.QApplication.instance", return_value=app):
            SingleTestScreen._on_exit_finalized(single, "back", True, "")
        app.show_test_selection.assert_called_once_with(source_screen=single)
        single.close()

    def test_full_test_return_uses_its_origin_and_ignores_a_stale_callback(self):
        full_test = self._window()
        selection = QMainWindow()
        app = SimpleNamespace(
            current_screen=full_test,
            _full_test_screen=full_test,
            show_test_selection=MagicMock(),
        )

        main3.HALApplication.on_full_test_return(app, full_test)
        app.show_test_selection.assert_called_once_with(source_screen=full_test)

        app.current_screen = selection
        app.show_test_selection.reset_mock()
        main3.HALApplication.on_full_test_return(app, full_test)
        app.show_test_selection.assert_not_called()

    def test_full_test_route_uses_exact_source_and_never_constructs_single_test(self):
        class Signal:
            def __init__(self):
                self.callback = None

            def connect(self, callback):
                self.callback = callback

        class FullWindow:
            def __init__(self):
                self.return_to_test_selection = Signal()
                self.return_to_connection = Signal()
                self.show = MagicMock()
                self.raise_ = MagicMock()
                self.activateWindow = MagicMock()

        selection = object()
        full = FullWindow()
        return_to_selection = MagicMock()
        app = SimpleNamespace(
            current_screen=selection,
            _connection_screen=SimpleNamespace(worker=None),
            _full_test_screen=None,
            _visited_test_mode=False,
            on_full_test_return=return_to_selection,
            on_disconnect_return=MagicMock(),
        )

        show_full_test_globals = main3.HALApplication.show_full_test.__globals__
        with patch.object(main3.HALApplication, "_navigate_screen") as navigate, \
                patch.dict(show_full_test_globals, {"FullTestScreen": MagicMock(return_value=full)}) as patched_globals, \
                patch("screens.single_test_interface.SingleTestScreen") as make_single:
            main3.HALApplication.show_full_test(app, source_screen=selection)
            self.assertEqual(patched_globals["FullTestScreen"].call_count, 1)
            make_single.assert_not_called()
            navigate.assert_called_once_with(app, selection, full)
            full.return_to_test_selection.callback()

        return_to_selection.assert_called_once_with(full)

    def test_exit_finalization_emits_one_back_navigation_signal(self):
        from screens.single_test_interface import SingleTestScreen
        from screens.full_test_screen import FullTestScreen

        class SingleRouteWindow(QMainWindow):
            return_to_test_selection = pyqtSignal()

        parent = self._window()
        single = SingleRouteWindow()
        single.show()
        single.previous_screen = parent
        single._exit_pending = True
        single._exit_action = "back"
        single._exit_cleanup_started = False
        single._exit_finalizer_started = False
        single._close_cleanup_failed = False
        single._abort_request_in_progress = True
        single.return_to_test_selection.connect(lambda: navigate_screen(single, parent))
        route_calls = []
        single.return_to_test_selection.connect(lambda: route_calls.append("back"))
        SingleTestScreen._on_exit_finalized(single, "back", True, "")
        SingleTestScreen._on_exit_finalized(single, "back", True, "")
        self.qt_app.processEvents()
        self.assertEqual(route_calls, ["back"])
        self.assertFalse(single.isVisible())
        self.assertTrue(parent.isVisible())
        parent.close()
        single.close()

        emitted = MagicMock()
        full = SimpleNamespace(
            _exit_pending=True, _exit_action="back", _exit_navigation_emitted=False,
            _exit_cleanup_started=False, _exit_finalizer_started=False,
            _exit_waiting_for_abort=True, _exit_waiting_for_completion=True,
            _close_cleanup_failed=False, _abort_request_in_progress=True,
            return_to_test_selection=SimpleNamespace(emit=emitted),
        )
        FullTestScreen._on_exit_finalized(full, "back", True, "")
        FullTestScreen._on_exit_finalized(full, "back", True, "")
        emitted.assert_called_once_with()
        self.assertFalse(full._exit_waiting_for_abort)
        self.assertFalse(full._exit_waiting_for_completion)

    def test_station_and_junction_restore_their_parent_and_hide_single_test(self):
        for screen_type in (StationBoxUI, JunctionBoxUI):
            with self.subTest(parent=screen_type.__name__):
                parent = self._window()
                child = self._window()
                parent.single_test = child
                parent.hide()
                self.qt_app.processEvents()

                screen_type._restore_after_single_test(parent, child)
                self.qt_app.processEvents()

                self.assertTrue(parent.isVisible())
                self.assertFalse(child.isVisible())

    def test_station_and_junction_back_routes_reuse_parent_screens_and_active_owner(self):
        from screens.lru_selection import Singletestselection
        from screens.single_test_interface import SingleTestScreen
        from screens.test_selection_screen import TestSelectionScreen

        selection = TestSelectionScreen()
        selection.show()
        app = SimpleNamespace(
            current_screen=selection,
            main_window=None,
            _navigation_in_progress=False,
            _navigation_screens=weakref.WeakSet((selection,)),
            _visited_test_mode=False,
            _test_selection_screen=selection,
            _connection_screen=None,
            _active_monitor=None,
        )
        app._navigate_screen = lambda source, destination: main3.HALApplication._navigate_screen(
            app, source, destination,
        )
        app.show_test_selection = lambda source_screen=None: main3.HALApplication.show_test_selection(
            app, source_screen,
        )
        selection.unit_test_requested.connect(
            lambda: main3.HALApplication.show_unit_test(app, selection)
        )

        with patch("core.navigation.QApplication.instance", return_value=app):
            selection.unit_test_btn.click()
            self.qt_app.processEvents()
            self.assertTrue(app._visited_test_mode)
            selector = selection.station_window
            self.assertIsInstance(selector, Singletestselection)
            self.assertIs(app.current_screen, selector)
            self.assertTrue(selector.isVisible())
            self.assertFalse(selection.isVisible())

            for child_name in ("station_window", "junction_window"):
                if child_name == "station_window":
                    selector.on_station_selected()
                    child = selector.station_window
                else:
                    selector.on_junction_selected()
                    child = selector.junction_window
                self.qt_app.processEvents()
                self.assertIs(app.current_screen, child)
                self.assertTrue(child.isVisible())
                self.assertFalse(selector.isVisible())

                class SingleRouteWindow(QMainWindow):
                    return_to_test_selection = pyqtSignal()

                single = SingleRouteWindow()
                single.previous_screen = child
                single._exit_pending = True
                single._exit_action = "back"
                single._exit_navigation_emitted = False
                single._exit_cleanup_started = False
                single._exit_finalizer_started = False
                single._exit_waiting_for_abort = True
                single._exit_waiting_for_completion = False
                single._close_cleanup_failed = False
                single._abort_request_in_progress = True
                single.return_to_test_selection.connect(
                    lambda parent=child, test=single: parent._restore_after_single_test(test)
                )
                self.assertTrue(main3.HALApplication._navigate_screen(app, child, single))
                SingleTestScreen._on_exit_finalized(single, "back", True, "")
                SingleTestScreen._on_exit_finalized(single, "back", True, "")
                self.qt_app.processEvents()
                self.assertIs(app.current_screen, child)
                self.assertTrue(child.isVisible())
                self.assertFalse(single.isVisible())
                single.close()

                back_button = child.findChildren(QPushButton)[0]
                back_button.click()
                self.qt_app.processEvents()
                self.assertIs(app.current_screen, selector)
                self.assertTrue(selector.isVisible())
                self.assertFalse(child.isVisible())

            selector.findChildren(QPushButton)[0].click()
            self.qt_app.processEvents()
            self.assertIs(app.current_screen, selection)
            self.assertTrue(selection.isVisible())
            self.assertFalse(selector.isVisible())

            class FullRouteWindow(QMainWindow):
                return_to_test_selection = pyqtSignal()

            full = FullRouteWindow()
            full.return_to_test_selection.connect(
                lambda: main3.HALApplication.on_full_test_return(app, full)
            )
            self.assertTrue(main3.HALApplication._navigate_screen(app, selection, full))
            full.return_to_test_selection.emit()
            self.qt_app.processEvents()
            self.assertIs(app.current_screen, selection)
            self.assertTrue(selection.isVisible())
            self.assertFalse(full.isVisible())
            full.close()

            # Reopening uses the cached selector and cached box screens.
            selection.unit_test_btn.click()
            self.qt_app.processEvents()
            self.assertIs(selection.station_window, selector)
            self.assertIs(app.current_screen, selector)

        selection.close()
        selector.close()
        selector.station_window.close()
        selector.junction_window.close()

    def test_local_navigation_uses_application_authority_when_available(self):
        source = self._window()
        destination = self._window()
        calls = []
        app = SimpleNamespace(
            _navigate_screen=lambda actual_source, actual_destination:
                calls.append((actual_source, actual_destination)) or True,
        )

        with patch("core.navigation.QApplication.instance", return_value=app):
            self.assertTrue(navigate_screen(source, destination))

        self.assertEqual(calls, [(source, destination)])


if __name__ == "__main__":
    unittest.main()
