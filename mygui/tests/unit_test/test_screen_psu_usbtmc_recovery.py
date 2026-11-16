"""Single/Full Test PSU USBTMC recovery and popup regressions (mocked VISA)."""

import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from dialogs.OperatorInfoPopup import OperatorInfoPopup
from psu.psu_transactions import run_screen_psu_command
from screens import full_test_screen, single_test_interface


class _Instrument:
    def __init__(self, output="ON", voltage="7.0"):
        self.output = output
        self.voltage = voltage
        self.writes = []
        self.queries = []
        self.fail_write_once = set()
        self.apply_before_failure = set()

    def write(self, command):
        self.writes.append(command)
        if command in self.fail_write_once:
            self.fail_write_once.remove(command)
            if command in self.apply_before_failure:
                self._apply(command)
            raise RuntimeError("VI_ERROR_IO: mocked USBTMC disconnect")
        self._apply(command)

    def _apply(self, command):
        if command.upper().startswith(":OUTP CH1,OFF") or command.upper().startswith("OUTP CH1,OFF"):
            self.output = "OFF"
        elif command.upper().startswith(":OUTP CH1,ON") or command.upper().startswith("OUTP CH1,ON"):
            self.output = "ON"
        elif command.upper().startswith("SOUR1:VOLT "):
            self.voltage = command.split()[-1]

    def query(self, command):
        self.queries.append(command)
        normalized = command.upper().replace(":", "")
        if "OUTP? CH1" in normalized:
            return self.output
        if "SOUR1VOLT?" in normalized:
            return self.voltage
        return "0"


class _ScreenHarness:
    def __init__(self, instrument):
        self.psu_inst = instrument
        self._psu_ready_event = threading.Event()
        self._psu_ready_event.set()
        self._psu_error_handled = False
        self._disconnect_in_progress = False
        self._reconnect_in_progress = False
        self.abort_event = threading.Event()
        self.recovery_count = 0
        self.transactions = []

    def _psu_transaction(self, operation):
        self.transactions.append(self.psu_inst)
        return operation(self.psu_inst)

    def _start_psu_reconnect_once(self):
        self.recovery_count += 1
        self._psu_ready_event.clear()
        self._psu_error_handled = False
        self._disconnect_in_progress = False
        self._reconnect_in_progress = False
        # Model the existing reconnect worker publishing its validated session.
        self.psu_inst = self.replacement
        self._psu_ready_event.set()


class ScreenPsuUsbRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_both_screen_command_methods_use_the_shared_recovery_runner(self):
        for module, screen_class in (
            (single_test_interface, single_test_interface.SingleTestScreen),
            (full_test_screen, full_test_screen.FullTestScreen),
        ):
            with self.subTest(screen=screen_class.__name__), patch.object(
                    module, "run_screen_psu_command", return_value="42") as runner:
                result = screen_class.psu_send_command(SimpleNamespace(), "MEAS:VOLT? CH1")
                self.assertEqual(result, "42")
                runner.assert_called_once()
                self.assertEqual(runner.call_args.args[1], "MEAS:VOLT? CH1")

    def test_ch1_off_reads_before_write_and_skips_replay_if_disconnect_write_took_effect(self):
        failed = _Instrument(output="ON")
        failed.fail_write_once.add(":OUTP CH1,OFF")
        failed.apply_before_failure.add(":OUTP CH1,OFF")
        replacement = _Instrument(output="OFF")
        screen = _ScreenHarness(failed)
        screen.replacement = replacement

        self.assertEqual(run_screen_psu_command(screen, ":OUTP CH1,OFF"), "")

        self.assertEqual(failed.queries, ["OUTP? CH1"])
        self.assertEqual(failed.writes, [":OUTP CH1,OFF"])
        self.assertEqual(replacement.queries, ["OUTP? CH1"])
        self.assertEqual(replacement.writes, [])
        self.assertEqual(screen.recovery_count, 1)

    def test_interrupted_voltage_is_read_back_then_replayed_and_verified(self):
        failed = _Instrument(voltage="7.0")
        failed.fail_write_once.add("SOUR1:VOLT 28.0")
        replacement = _Instrument(voltage="7.0")
        screen = _ScreenHarness(failed)
        screen.replacement = replacement

        self.assertEqual(run_screen_psu_command(screen, "SOUR1:VOLT 28.0"), "")

        self.assertEqual(replacement.queries, ["SOUR1:VOLT?"] * 2)
        self.assertEqual(replacement.writes, ["SOUR1:VOLT 28.0"])
        self.assertEqual(replacement.voltage, "28.0")

    def test_interrupted_voltage_already_at_target_is_not_replayed(self):
        failed = _Instrument(voltage="28.0")
        failed.fail_write_once.add("SOUR1:VOLT 28.0")
        failed.apply_before_failure.add("SOUR1:VOLT 28.0")
        replacement = _Instrument(voltage="28.0")
        screen = _ScreenHarness(failed)
        screen.replacement = replacement

        self.assertEqual(run_screen_psu_command(screen, "SOUR1:VOLT 28.0"), "")

        self.assertEqual(replacement.queries, ["SOUR1:VOLT?"])
        self.assertEqual(replacement.writes, [])

    def test_psu_retry_abort_popup_splits_left_and_right_with_40px_buttons(self):
        popup = OperatorInfoPopup(
            "PSU Disconnected", "Check PSU power, USB cable and USBTMC recognition.",
            buttons="retry_abort", split_retry_buttons=True,
        )
        popup.retry_btn.setText("Retry Connection")
        popup.abort_btn.setText("Abort Test / Close")
        popup.show()
        self.app.processEvents()
        try:
            self.assertEqual(popup.retry_btn.height(), 40)
            self.assertEqual(popup.abort_btn.height(), 40)
            self.assertIn("background-color: #1976d2", popup.retry_btn.styleSheet())
            self.assertLess(popup.retry_btn.geometry().right(), popup.abort_btn.geometry().left())
            self.assertIn("USBTMC", popup.message_label.text())
            self.assertNotIn("VI_ERROR", popup.message_label.text())
        finally:
            popup.close()


if __name__ == "__main__":
    unittest.main()
