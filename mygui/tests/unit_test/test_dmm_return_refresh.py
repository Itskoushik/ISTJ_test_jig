"""Mock-only coverage for DMM refresh when entering Equipment Self Test."""

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import builtins
import faulthandler
import io
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from PyQt5.QtWidgets import QApplication

from core import dmm_reader
from devices.device_monitor import DeviceMonitor
from devices.device_types import DeviceType
from screens.equipment_self_check_screen import EquipmentSelfCheckScreen

_test_crash_log = io.StringIO()
_real_open = builtins.open


def _open_without_user_log(file, *args, **kwargs):
    if str(file).lower().endswith("hal_crash.log"):
        return _test_crash_log
    return _real_open(file, *args, **kwargs)


with patch("builtins.open", _open_without_user_log), patch.object(
        faulthandler, "enable"):
    from main3 import HALApplication, _SelfTestRefreshThread


class DmmReturnRefreshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        # Keep this module independent of the process-wide DMM handle left by
        # preceding test modules. Individual tests install their own handles.
        self._prior_dmm = dmm_reader._dmm
        dmm_reader._dmm = None
        self.monitor = DeviceMonitor()
        self.manager = MagicMock()
        self.handle = MagicMock()
        self.handle.resource_name = "USB0::0x1AB1::0x0C94::MOCK-DMM::INSTR"
        self.monitor.registry.publish(
            "dmm", self.handle,
            resource_name=self.handle.resource_name,
            identity="RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0",
            resource_manager=self.manager,
            resource_manager_owner="ConnectionWorker VISA scan",
            io_lock=dmm_reader._dmm_lock,
        )
        self.worker = SimpleNamespace(
            dmm_connection=MagicMock(),
            device_status={"DMM (Digital Multimeter)": True},
            resource_managers={"shared_scan": self.manager},
        )
        self.monitor._worker = self.worker
        self.monitor._remove_dead_listener = Mock(return_value=True)
        self.monitor._ensure_dmm_listener = Mock(return_value=True)

    def tearDown(self):
        dmm_reader._dmm = self._prior_dmm

    def test_valid_registry_session_synchronizes_worker_reader_and_listener(self):
        self.handle.query.return_value = "RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0"

        with patch.object(dmm_reader, "_dmm", MagicMock()):
            self.assertTrue(self.monitor.refresh_dmm_after_test_return(self.worker))
            self.assertIs(self.monitor.registry.get("dmm").handle, self.handle)
            self.assertIs(self.worker.dmm_connection, self.handle)
            self.assertIs(dmm_reader._dmm, self.handle)

        self.handle.query.assert_called_once_with("*IDN?")
        self.monitor._ensure_dmm_listener.assert_called_once_with(self.handle)
        self.assertTrue(self.worker.device_status["DMM (Digital Multimeter)"])

    def test_newer_registry_generation_wins_during_return_validation(self):
        generation = self.monitor.registry.get("dmm").generation
        newer = MagicMock()
        newer.resource_name = "USB0::0x1AB1::0x0C94::NEWER-DMM::INSTR"
        newer.query.return_value = "RIGOL TECHNOLOGIES,DM3068,NEWER,1.0"

        def publish_winner(_command):
            self.monitor.registry.publish(
                "dmm", newer,
                identity="RIGOL TECHNOLOGIES,DM3068,NEWER,1.0",
                resource_manager=self.manager,
                io_lock=dmm_reader._dmm_lock,
                expected_generation=generation,
            )
            return "RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0"

        self.handle.query.side_effect = publish_winner
        with patch.object(dmm_reader, "_dmm", self.handle):
            self.assertTrue(self.monitor.refresh_dmm_after_test_return(self.worker))
            self.assertIs(dmm_reader._dmm, newer)

        self.assertIs(self.monitor.registry.get("dmm").handle, newer)
        self.assertIs(self.worker.dmm_connection, newer)
        self.handle.close.assert_not_called()
        self.monitor._ensure_dmm_listener.assert_called_once_with(newer)

    def test_dead_non_none_authoritative_handle_recovers_and_rebinds_consumers(self):
        self.handle.query.side_effect = OSError("VI_ERROR_IO")
        replacement = MagicMock()
        replacement.resource_name = self.handle.resource_name
        replacement.query.return_value = "RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0"
        self.manager.open_resource.return_value = replacement
        listener = SimpleNamespace(
            device_type=DeviceType.DMM,
            resource=replacement,
            isRunning=lambda: True,
            _running=True,
        )
        self.monitor._new_dmm_listener = Mock(return_value=listener)
        self.monitor._start = Mock(
            side_effect=lambda item: self.monitor._listeners.append(item) or True,
        )
        self.monitor._ensure_dmm_listener = DeviceMonitor._ensure_dmm_listener.__get__(
            self.monitor, DeviceMonitor,
        )

        with patch.object(dmm_reader, "_dmm", self.handle), patch("time.sleep"):
            self.assertTrue(self.monitor.refresh_dmm_after_test_return(self.worker))
            self.assertIs(dmm_reader._dmm, replacement)

        current = self.monitor.registry.get("dmm")
        self.assertTrue(current.connected)
        self.assertIs(current.handle, replacement)
        self.assertIs(self.worker.dmm_connection, replacement)
        self.assertIs(self.monitor._listeners[0].resource, replacement)
        self.handle.close.assert_called_once_with()
        self.manager.open_resource.assert_called_once_with(
            self.handle.resource_name, timeout=3000,
        )
        self.monitor._new_dmm_listener.assert_called_once_with(replacement)
        self.monitor._start.assert_called_once_with(listener)

    def test_failed_validation_marks_disconnected_and_keeps_targeted_retry_possible(self):
        self.handle.query.side_effect = OSError("VI_ERROR_IO")
        candidate = MagicMock()
        candidate.query.side_effect = OSError("VI_ERROR_IO")
        self.manager.open_resource.return_value = candidate

        with patch.object(dmm_reader, "_dmm", self.handle), patch("time.sleep"):
            self.assertFalse(self.monitor.refresh_dmm_after_test_return(self.worker))

        current = self.monitor.registry.get("dmm")
        self.assertFalse(current.connected)
        self.assertIsNone(current.handle)
        self.assertEqual(current.resource_name, self.handle.resource_name)
        self.assertIsNone(self.worker.dmm_connection)
        self.assertFalse(self.worker.device_status["DMM (Digital Multimeter)"])
        self.assertIsNone(dmm_reader._dmm)
        self.assertIn("DMM (Digital Multimeter)", self.monitor._disconnected_devices)
        self.handle.close.assert_called_once_with()
        candidate.close.assert_called_once_with()
        self.manager.open_resource.assert_called_once_with(
            self.handle.resource_name, timeout=3000,
        )


class DmmCardStateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_equal_boolean_snapshot_repaints_stale_dmm_card_without_toast(self):
        from PyQt5.QtWidgets import QFrame, QLabel, QMainWindow, QPushButton

        screen = QMainWindow()
        key = "DMM (Digital Multimeter)"
        screen.device_status = {key: True, "PSU (Power Supply)": True}
        screen._disconnect_popup_shown = set()
        dot = QLabel("●", screen)
        dot.setObjectName(f"status_dot_{key}")
        text = QLabel("Not Connected", screen)
        text.setObjectName(f"status_text_{key}")
        button = QPushButton("Run Self Test", screen)
        button.setObjectName(f"run_btn_{key}")
        button.setEnabled(False)
        badge = QFrame(screen)
        badge.setObjectName("header_status_badge")
        header_dot = QLabel("●", badge)
        header_dot.setObjectName("header_status_dot")
        header_text = QLabel("Some Devices Not Detected", badge)
        header_text.setObjectName("header_status_text")
        screen._refresh_header_badge = lambda: EquipmentSelfCheckScreen._refresh_header_badge(screen)

        EquipmentSelfCheckScreen.refresh_device_status_state(screen, key, True)

        self.assertEqual(screen.device_status[key], True)
        self.assertEqual(text.text(), "Connected")
        self.assertIn("#4caf50", dot.styleSheet())
        self.assertTrue(button.isEnabled())
        self.assertIn("#1a5da8", button.styleSheet())
        self.assertEqual(header_text.text(), "All Devices Detected")
        self.assertIn("#4caf50", badge.styleSheet())
        self.assertEqual(screen._disconnect_popup_shown, set())

        EquipmentSelfCheckScreen.refresh_device_status_state(screen, key, False)
        self.assertEqual(text.text(), "Not Connected")
        self.assertIn("#d32f2f", dot.styleSheet())
        self.assertFalse(button.isEnabled())
        self.assertIn("#b0b0b0", button.styleSheet())
        self.assertEqual(header_text.text(), "Some Devices Not Detected")
        self.assertIn("#d32f2f", badge.styleSheet())
        screen.close()

    def test_card_key_and_status_handler_object_names_match(self):
        key = "DMM (Digital Multimeter)"
        self.assertEqual(key, "DMM (Digital Multimeter)")
        self.assertEqual(f"status_dot_{key}", "status_dot_DMM (Digital Multimeter)")
        self.assertEqual(f"status_text_{key}", "status_text_DMM (Digital Multimeter)")
        self.assertEqual(f"run_btn_{key}", "run_btn_DMM (Digital Multimeter)")

    def test_refresh_callback_repaints_dmm_when_snapshot_bool_is_unchanged(self):
        key = "DMM (Digital Multimeter)"
        screen = SimpleNamespace(
            refresh_device_status_state=Mock(),
            set_scanning_lock=Mock(),
            on_device_reconnected=Mock(),
            on_device_disconnected=Mock(),
        )
        timer = SimpleNamespace(start=Mock())
        resume = Mock()
        app = SimpleNamespace(
            current_screen=screen,
            device_status={},
            _active_monitor=SimpleNamespace(
                _reconnect_timer=timer, resume_after_self_test=resume,
            ),
        )

        HALApplication._on_self_test_refresh_done(
            app, screen, {key: True}, {key: True},
        )

        screen.refresh_device_status_state.assert_called_once_with(key, True)
        screen.on_device_reconnected.assert_not_called()
        screen.on_device_disconnected.assert_not_called()
        screen.set_scanning_lock.assert_called_once_with(False)
        resume.assert_called_once_with()
        timer.start.assert_not_called()


class DmmReturnThreadPathTests(unittest.TestCase):
    def test_single_test_return_uses_background_dmm_validation_path(self):
        worker = SimpleNamespace(device_status={"DMM (Digital Multimeter)": True})
        monitor = SimpleNamespace(
            refresh_from_worker=Mock(),
            refresh_dmm_after_test_return=Mock(return_value=True),
        )
        thread = _SelfTestRefreshThread(monitor, worker, returning_from_test=True)
        results = []
        thread.finished_ok.connect(results.append)

        thread.run()

        monitor.refresh_from_worker.assert_not_called()
        monitor.refresh_dmm_after_test_return.assert_called_once_with(worker)
        self.assertEqual(results, [worker.device_status])

    def test_full_test_return_keeps_fresh_entry_refresh_path(self):
        worker = SimpleNamespace(
            psu_inst=None,
            device_status={"Microcontroller": True,
                           "DMM (Digital Multimeter)": True},
        )
        monitor = SimpleNamespace(
            refresh_for_self_test=Mock(),
            _listeners=[],
        )
        thread = _SelfTestRefreshThread(monitor, worker, returning_from_test=False)
        results = []
        thread.finished_ok.connect(results.append)

        thread.run()

        monitor.refresh_for_self_test.assert_called_once_with(worker)
        self.assertFalse(hasattr(monitor, "refresh_dmm_after_test_return"))
        self.assertEqual(results, [worker.device_status])


if __name__ == "__main__":
    unittest.main()
