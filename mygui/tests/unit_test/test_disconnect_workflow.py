"""Mock-only tests for Test Selection disconnect and PSU shutdown verification."""

import threading
import unittest
import builtins
import importlib
import io
import sys
from types import MethodType, SimpleNamespace
from unittest.mock import MagicMock, call, patch

from screens.test_selection_screen import DisconnectPopup, DisconnectWorker, TestSelectionScreen
from devices.instrument_registry import InstrumentRegistry
from workers.connection_worker import ConnectionWorker
from devices.device_monitor import DeviceMonitor
from PyQt5.QtWidgets import QApplication, QMainWindow
from PyQt5.QtTest import QSignalSpy


class DisconnectHandshakeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _screen(self, handle, manager=None, address="USB::RIGOL::DP832"):
        shared_lock = threading.RLock()
        session = SimpleNamespace(
            handle=handle,
            resource_name=address,
            resource_manager=manager,
            connected=handle is not None,
            io_lock=shared_lock,
        )
        worker = SimpleNamespace(
            psu_inst=handle,
            psu_lock=shared_lock,
            psu_connection=address,
            psu_session=session,
            psu_io_quiesced=True,
            resource_managers={"psu": manager},
            device_status={"PSU (Power Supply)": True, "Microcontroller": True},
        )
        screen = SimpleNamespace(
            connection_worker=worker,
            device_monitor=None,
            _disconnect_diagnostic="",
        )
        screen.perform_disconnect_handshake = MethodType(
            TestSelectionScreen.perform_disconnect_handshake, screen
        )
        screen._set_disconnect_state_disconnected = MethodType(
            TestSelectionScreen._set_disconnect_state_disconnected, screen
        )
        return screen, worker

    @staticmethod
    def _valid_handle(states=("OFF", "OFF", "OFF")):
        handle = MagicMock()
        handle.resource_name = "USB::RIGOL::DP832"
        handle.query.side_effect = [states[-1]]
        return handle

    def test_success_verifies_only_ch3_and_preserves_ch1_ch2(self):
        handle = self._valid_handle()
        screen, worker = self._screen(handle, manager=MagicMock())

        self.assertTrue(screen.perform_disconnect_handshake())
        self.assertEqual(handle.query.call_args_list, [call("OUTP? CH3")])
        self.assertEqual([c.args[0] for c in handle.write.call_args_list], ["OUTP CH3,OFF"])
        self.assertIsNone(worker.psu_inst)
        self.assertFalse(worker.device_status["PSU (Power Supply)"])
        self.assertFalse(worker.device_status["Microcontroller"])

    def test_monitor_absent_uses_connection_worker_shared_lock(self):
        handle = self._valid_handle()
        screen, worker = self._screen(handle, manager=MagicMock())
        self.assertIs(worker.psu_lock, worker.psu_session.io_lock)
        self.assertTrue(screen.perform_disconnect_handshake())
        handle.write.assert_called_once_with("OUTP CH3,OFF")

    def test_successful_disconnect_closes_published_owner_handle_not_monitor_cache(self):
        authoritative = self._valid_handle()
        cached = MagicMock()
        screen, worker = self._screen(authoritative, manager=MagicMock())
        monitor_lock = worker.psu_lock
        monitor = SimpleNamespace(
            registry=SimpleNamespace(
                get=lambda _key: SimpleNamespace(
                    connected=True, handle=cached,
                ),
                mark_disconnected=MagicMock(),
            ),
            _psu_lock=monitor_lock,
            _worker=None,
            pause_for_self_test=MagicMock(return_value=True),
            resume_after_self_test=MagicMock(),
        )
        screen.device_monitor = monitor
        self.assertTrue(screen.perform_disconnect_handshake())
        authoritative.close.assert_called_once_with()
        cached.close.assert_not_called()
        self.assertIsNone(worker.psu_inst)
        monitor.registry.mark_disconnected.assert_called()

    def test_connection_worker_lock_is_shared_with_device_monitor(self):
        worker = ConnectionWorker()
        monitor = DeviceMonitor()
        monitor.publish_worker_sessions = MagicMock()
        monitor._start = MagicMock()
        worker.device_status = {}
        try:
            monitor.start_all(worker)
            self.assertIs(monitor._psu_lock, worker.psu_lock)
            session_lock = worker.psu_lock
            self.assertTrue(session_lock.acquire(blocking=False))
            session_lock.release()
        finally:
            monitor._reconnect_timer.stop()
            monitor.deleteLater()

    def test_owner_replacement_updates_application_monitor_registry(self):
        worker = ConnectionWorker()
        worker.device_status = {"PSU (Power Supply)": True}
        worker.resource_managers["psu"] = MagicMock()
        original = MagicMock()
        original.resource_name = "USB::RIGOL::DP832"
        worker.psu_inst = original
        monitor = DeviceMonitor()
        monitor._start = MagicMock()
        try:
            monitor.start_all(worker)
            replacement = MagicMock()
            replacement.resource_name = original.resource_name

            worker.publish_psu_session(replacement, "mock reconnect")

            self.assertIs(worker.psu_inst, replacement)
            self.assertIs(monitor.registry.get("psu").handle, replacement)
            self.assertIs(monitor.registry.get("psu").io_lock, worker.psu_lock)
        finally:
            monitor._reconnect_timer.stop()
            monitor.deleteLater()

    def test_ch3_on_readback_fails_and_preserves_owner_session_for_retry(self):
        handle = MagicMock()
        handle.query.return_value = "ON"
        screen, worker = self._screen(handle)
        self.assertFalse(screen.perform_disconnect_handshake())
        self.assertIn("CH3 OFF was not verified", screen._disconnect_diagnostic)
        self.assertIs(worker.psu_inst, handle)
        handle.write.assert_called_once_with("OUTP CH3,OFF")

    def test_ch3_readback_exception_fails_without_discovery_or_session_close(self):
        handle = MagicMock()
        handle.query.side_effect = OSError("readback timeout")
        screen, worker = self._screen(handle, manager=MagicMock())
        with patch("psu.psu_helpers.find_psu_specific", side_effect=AssertionError("must not discover")):
            self.assertFalse(screen.perform_disconnect_handshake())
        self.assertIn("readback timeout", screen._disconnect_diagnostic)
        self.assertIs(worker.psu_inst, handle)
        handle.close.assert_not_called()

    def test_device_monitor_is_quiesced_during_disconnect(self):
        handle = self._valid_handle()
        screen, worker = self._screen(handle)
        monitor = MagicMock()
        monitor._psu_lock = worker.psu_lock
        monitor.pause_for_self_test.return_value = True
        screen.device_monitor = monitor
        self.assertTrue(screen.perform_disconnect_handshake())
        monitor.pause_for_self_test.assert_called_once_with()
        monitor.resume_after_self_test.assert_not_called()

    def test_monitor_resumes_when_ch3_shutdown_fails(self):
        handle = MagicMock()
        handle.query.return_value = "ON"
        screen, worker = self._screen(handle)
        monitor = MagicMock()
        monitor._psu_lock = worker.psu_lock
        monitor.pause_for_self_test.return_value = True
        screen.device_monitor = monitor
        self.assertFalse(screen.perform_disconnect_handshake())
        monitor.resume_after_self_test.assert_called_once_with()
        self.assertIs(worker.psu_inst, handle)

    def test_disconnect_issues_no_ch1_or_ch2_output_command(self):
        handle = self._valid_handle()
        screen, _worker = self._screen(handle)
        self.assertTrue(screen.perform_disconnect_handshake())
        commands = [item.args[0] for item in handle.write.call_args_list]
        self.assertEqual(commands, ["OUTP CH3,OFF"])
        self.assertFalse(any("CH1" in command or "CH2" in command for command in commands))

    def test_success_completion_emits_navigation_once(self):
        popup = MagicMock()
        signal = MagicMock()
        screen = SimpleNamespace(
            _disconnect_popup=popup,
            _disconnect_worker=None,
            _disconnect_navigation_pending=False,
            return_to_connection=signal,
            close=MagicMock(),
        )
        screen._on_disconnect_complete = MethodType(
            TestSelectionScreen._on_disconnect_complete, screen
        )
        screen._finish_disconnect_navigation = MethodType(
            TestSelectionScreen._finish_disconnect_navigation, screen
        )
        with patch("screens.test_selection_screen.QTimer.singleShot") as single_shot:
            screen._on_disconnect_complete(True, "")
            single_shot.assert_called_once_with(700, screen._finish_disconnect_navigation)
        screen._finish_disconnect_navigation()
        screen._finish_disconnect_navigation()
        popup.accept.assert_called_once_with()
        signal.emit.assert_called_once_with()
        screen.close.assert_called_once_with()

    def test_disconnect_worker_runs_handshake_off_caller_thread(self):
        screen = TestSelectionScreen()
        caller_thread = threading.get_ident()
        worker_thread = []
        screen.perform_disconnect_handshake = lambda: worker_thread.append(threading.get_ident()) or True
        worker = DisconnectWorker(screen)
        worker.start()
        self.assertTrue(worker.wait(2000))
        self.assertEqual(len(worker_thread), 1)
        self.assertNotEqual(worker_thread[0], caller_thread)
        screen.close()

    def test_selection_disconnect_does_not_bypass_missing_app_coordinator(self):
        popup = SimpleNamespace(
            state="CONFIRMATION", set_working=MagicMock(), set_failed=MagicMock()
        )
        screen = SimpleNamespace(
            _disconnect_popup=popup, _disconnect_worker=None,
            _disconnect_navigation_pending=False, _disconnect_diagnostic="",
        )
        with patch("screens.test_selection_screen.QApplication.instance", return_value=object()), \
             patch("screens.test_selection_screen.DisconnectWorker") as worker:
            TestSelectionScreen._start_disconnect(screen, popup)

        popup.set_working.assert_called_once_with()
        popup.set_failed.assert_called_once()
        self.assertIn("coordinator is unavailable", popup.set_failed.call_args.args[0])
        worker.assert_not_called()

    def test_cancel_closes_confirmation_without_starting_shutdown(self):
        screen = TestSelectionScreen()
        screen.perform_disconnect_handshake = MagicMock()
        navigation = QSignalSpy(screen.return_to_connection)

        def cancel_dialog():
            popup = screen._disconnect_popup
            popup.no_btn.click()
            return popup.result()

        with patch.object(DisconnectPopup, "exec_", side_effect=cancel_dialog):
            screen.disconnect_and_return()

        screen.perform_disconnect_handshake.assert_not_called()
        self.assertEqual(len(navigation), 0)
        self.assertIsNone(screen._disconnect_popup)
        self.assertIsNone(screen._disconnect_worker)
        screen.close()

    def test_application_navigation_shows_new_connection_screen(self):
        # main3 installs a crash log in Path.home() at import time. Keep the
        # test hardware-free and redirect that one file handle to memory.
        crash_stream = io.StringIO()
        real_open = builtins.open

        def safe_open(file, *args, **kwargs):
            if str(file).endswith("hal_crash.log"):
                return crash_stream
            return real_open(file, *args, **kwargs)

        old_excepthook = sys.excepthook
        main = None
        try:
            with patch("builtins.open", side_effect=safe_open), \
                    patch("faulthandler.enable"):
                main = importlib.import_module("main3")

            worker = SimpleNamespace(
                psu_inst=MagicMock(),
                device_status={"PSU (Power Supply)": True, "Microcontroller": True},
            )
            monitor = SimpleNamespace(
                stop_all=MagicMock(), _worker=worker,
                registry=InstrumentRegistry(),
            )
            source_screen = QMainWindow()
            old_connection = QMainWindow()
            old_selection = QMainWindow()
            source_screen.show()
            app = SimpleNamespace(
                current_screen=source_screen, main_window=None,
                _navigation_in_progress=False,
                _navigation_screens={source_screen, old_connection, old_selection},
                _active_monitor=monitor, _connection_screen=old_connection,
                _test_selection_screen=old_selection, logged_in_name="operator",
                logged_in_emp_id="123",
            )
            app.show_connection = MethodType(main.HALApplication.show_connection, app)
            app.on_disconnect_return = MethodType(main.HALApplication.on_disconnect_return, app)
            app.on_connection_complete = MagicMock()
            app.show_login = MagicMock()
            connection_screen = QMainWindow()
            connection_screen.test_selection_requested = SimpleNamespace(connect=MagicMock())
            connection_screen.logout_requested = SimpleNamespace(connect=MagicMock())
            connection_screen.show = MagicMock(side_effect=connection_screen.show)
            connection_screen.raise_ = MagicMock(side_effect=connection_screen.raise_)
            with patch.object(main, "ConnectionScreen", return_value=connection_screen), \
                    patch.object(main.QApplication, "processEvents"):
                app.on_disconnect_return()

            self.assertIs(app.current_screen, connection_screen)
            connection_screen.show.assert_called_once_with()
            connection_screen.raise_.assert_called_once_with()
            self.assertFalse(source_screen.isVisible())
            self.assertTrue(connection_screen.isVisible())
            monitor.stop_all.assert_called_once_with()
            self.assertIsNone(app._active_monitor)
            source_screen.close()
            old_connection.close()
            old_selection.close()
            connection_screen.close()
        finally:
            if main is not None:
                main.qInstallMessageHandler(None)
            sys.excepthook = old_excepthook
            sys.modules.pop("main3", None)
            crash_stream.close()



if __name__ == "__main__":
    unittest.main()
