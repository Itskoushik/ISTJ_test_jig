"""Equipment Self Test lifecycle and passive connection-UI regressions."""

import os
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QDialog, QFrame, QLabel, QMainWindow, QPushButton

from screens import equipment_self_check_screen as equipment


class EquipmentSelfTestSilentStatusUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_screen(self):
        screen = equipment.EquipmentSelfCheckScreen.__new__(equipment.EquipmentSelfCheckScreen)
        QMainWindow.__init__(screen)
        screen._monitor = None
        screen._equipment_test_active = False
        screen._equipment_test_generation = 0
        screen._equipment_test_finalizing = False
        screen._deferred_device_status = {}
        from threading import Lock
        screen._equipment_test_status_lock = Lock()
        screen._deferred_self_test_cleanup_errors = []
        screen._active_self_test_dialogs = []
        screen._disconnect_popup_shown = set()
        screen.device_status = {
            "PSU (Power Supply)": True,
            "Audio Analyzer": True,
            "Microcontroller": True,
            "DMM (Digital Multimeter)": True,
            "Oscilloscope": True,
            "Ethernet": True,
            "RS232": True,
            "RS422": True,
        }
        screen.last_test_times = {}
        screen.db = Mock()
        return screen

    def test_apx_api_readiness_shows_connected_and_all_devices_detected(self):
        screen = self.make_screen()
        key = "Audio Analyzer"
        dot = QLabel("●", screen)
        dot.setObjectName(f"status_dot_{key}")
        text = QLabel("Connected", screen)
        text.setObjectName(f"status_text_{key}")
        button = QPushButton(screen)
        button.setObjectName(f"run_btn_{key}")
        badge = QFrame(screen)
        badge.setObjectName("header_status_badge")
        header_dot = QLabel("●", badge)
        header_dot.setObjectName("header_status_dot")
        header_text = QLabel("All Devices Detected", badge)
        header_text.setObjectName("header_status_text")

        screen._refresh_header_badge = lambda: equipment.EquipmentSelfCheckScreen._refresh_header_badge(screen)
        equipment.EquipmentSelfCheckScreen.refresh_device_status_state(screen, key, True)

        self.assertEqual(text.text(), "Connected")
        self.assertIn("#4caf50", dot.styleSheet())
        self.assertTrue(button.isEnabled())
        self.assertEqual(header_text.text(), "All Devices Detected")
        self.assertIn("#4caf50", badge.styleSheet())
        screen.close()

    def test_individual_worker_gate_is_active_before_dialog_constructs(self):
        screen = self.make_screen()
        observed = []
        dialog = QDialog(screen)

        def construct(*args, **kwargs):
            observed.append(screen._equipment_test_active)
            return dialog

        with patch.object(equipment, "SelfTestDialog", side_effect=construct):
            screen.on_run_device_self_test("DMM (Digital Multimeter)")

        self.assertEqual(observed, [True])
        self.assertIn(dialog, screen._active_self_test_dialogs)
        dialog.done(0)
        self.app.processEvents()
        self.app.processEvents()
        self.assertFalse(screen._equipment_test_active)

    def test_run_all_gate_is_active_before_worker_construction(self):
        screen = self.make_screen()
        observed = []
        dialog = QDialog(screen)

        def construct(*args, **kwargs):
            observed.append(screen._equipment_test_active)
            return dialog

        with patch.object(equipment, "SelfTestDialog", side_effect=construct):
            screen.on_run_all_self_tests()

        self.assertEqual(observed, [True])
        self.assertIn(dialog, screen._active_self_test_dialogs)

    def test_merged_interface_gate_is_active_before_dialog_construction(self):
        screen = self.make_screen()
        observed = []
        dialog = QDialog(screen)

        def construct(*args, **kwargs):
            observed.append(screen._equipment_test_active)
            return dialog

        with patch.object(equipment, "SerialTerminalDialog", side_effect=construct):
            screen._on_merged_self_test("RS232", None)

        self.assertEqual(observed, [True])
        self.assertIn(dialog, screen._active_self_test_dialogs)

    def test_reconnect_and_disconnect_are_deferred_without_toasts(self):
        screen = self.make_screen()
        screen._begin_equipment_test_lifecycle()
        with patch.object(equipment, "DisconnectToast") as toast:
            screen.on_device_reconnected("Microcontroller")
            screen.on_device_disconnected("DMM (Digital Multimeter)", "lost")

        toast.assert_not_called()
        self.assertEqual(screen._deferred_device_status, {
            "Microcontroller": True,
            "DMM (Digital Multimeter)": False,
        })

    def test_status_refresh_and_searching_do_not_repaint_during_test(self):
        screen = self.make_screen()
        screen._begin_equipment_test_lifecycle()
        with patch.object(screen, "findChild") as find_child:
            screen.refresh_device_status_state("PSU (Power Supply)", False)
            screen.set_istj_searching()
        find_child.assert_not_called()
        self.assertTrue(screen.device_status["PSU (Power Supply)"])
        self.assertFalse(screen._deferred_device_status["PSU (Power Supply)"])

    def test_run_buttons_and_merged_radio_remain_locked_until_dialog_finished(self):
        screen = self.make_screen()
        from PyQt5.QtWidgets import QPushButton, QRadioButton
        run = QPushButton()
        radio = QRadioButton()
        run.setEnabled(False)
        radio.setEnabled(False)
        screen.findChild = Mock(side_effect=lambda cls, name=None: run if cls is QPushButton else None)
        screen.findChildren = Mock(return_value=[radio])
        screen._begin_equipment_test_lifecycle()
        screen._set_self_test_run_lock(False)
        self.assertFalse(run.isEnabled())
        self.assertFalse(radio.isEnabled())

    def test_authoritative_status_is_refreshed_after_close_and_gate_releases(self):
        screen = self.make_screen()
        screen._begin_equipment_test_lifecycle()
        screen._defer_device_status_update("Ethernet", False, "test")
        generation = screen._equipment_test_generation
        screen._active_self_test_dialogs = []
        with patch.object(screen, "_authoritative_equipment_status_snapshot", return_value={"Ethernet": False}), \
                patch.object(screen, "refresh_device_status_state") as refresh:
            screen._finish_equipment_test_lifecycle(generation)

        refresh.assert_called_once_with("Ethernet", False, _lifecycle_refresh=True)
        self.assertFalse(screen._equipment_test_active)
        self.assertEqual(screen.device_status["Ethernet"], False)

    def test_idle_reconnect_keeps_existing_toast_behavior(self):
        screen = self.make_screen()
        with patch.object(equipment, "DisconnectToast") as toast:
            screen.on_device_reconnected("Ethernet")
        toast.assert_called_once()

    def test_stale_idle_callback_is_ignored_against_authoritative_registry(self):
        screen = self.make_screen()
        handle = Mock(is_open=True)
        session = Mock(connected=False, handle=None, generation=4)
        screen._monitor = Mock()
        screen._monitor.registry.get.return_value = session
        with patch.object(equipment, "DisconnectToast") as toast:
            screen.on_device_reconnected("Microcontroller")
        toast.assert_not_called()

    def test_recovery_status_log_goes_to_terminal_without_hiding_test_logs(self):
        dlg = equipment.SelfTestDialog.__new__(equipment.SelfTestDialog)
        QDialog.__init__(dlg)
        dlg._abort_requested = False
        dlg._append = Mock()
        with patch("builtins.print") as terminal:
            equipment.SelfTestDialog._on_log(
                dlg, "Oscilloscope reconnected successfully.", False,
            )
        dlg._append.assert_not_called()
        terminal.assert_called_once()
        equipment.SelfTestDialog._on_log(dlg, "DMM: 12.3 ohm", False)
        dlg._append.assert_called_once_with("DMM: 12.3 ohm", False)

    def test_abort_relay_cleanup_failure_is_deferred_until_self_test_closes(self):
        screen = self.make_screen()
        screen._begin_equipment_test_lifecycle()
        dlg = equipment.SelfTestDialog.__new__(equipment.SelfTestDialog)
        QDialog.__init__(dlg, screen)
        dlg._abort_cleanup_done = False
        dlg._abort_cleanup_event = __import__("threading").Event()
        dlg._worker = Mock(_current_device_name="Microcontroller", all_devices=False)
        dlg._append = Mock()
        failed_dialog = Mock(failed=["set_s32_on"])
        with patch("core.self_test_relay_manager.relays_for_device", return_value=["set_s32_on"]), \
                patch("core.self_test_relay_manager.AbortRelayCleanupDialog", return_value=failed_dialog):
            dlg._run_abort_relay_cleanup()
        self.assertEqual(len(screen._deferred_self_test_cleanup_errors), 1)
        self.assertTrue(dlg._abort_cleanup_event.is_set())


if __name__ == "__main__":
    unittest.main()
