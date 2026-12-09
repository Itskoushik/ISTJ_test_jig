"""Regressions for keeping PSU CH3 energized during Equipment Self Test."""

import unittest
import io
from contextlib import redirect_stdout
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

from screens.equipment_self_check_screen import SelfTestWorker
from tests import self_dmm, self_istj, self_psu
from devices.power_supply import check_current_ch3
from core.stm32_commands import STM32RelayController


class EquipmentCh3PreservationTests(unittest.TestCase):
    @staticmethod
    def _run_pre_step(ch3_query, readiness_status="SYNC_CONFIRMED"):
        worker = SelfTestWorker("All Devices", True, ["Microcontroller"], [], monitor=None)
        worker.psu.psu_inst = MagicMock()
        worker.psu.psu_inst.query.side_effect = ch3_query
        worker.psu.find_psu = Mock(return_value=worker.psu.psu_inst)
        def psu_command(command, _retries=3):
            if "?" in command:
                return str(worker.psu.psu_inst.query(command)).strip()
            return ""
        worker.psu.psu_send_command = Mock(side_effect=psu_command)
        worker.psu.ensure_channel_off = Mock(return_value=True)
        worker.psu.worker_ch3_5v = Mock()
        worker.abortable_sleep = Mock()
        worker._wait_for_istj_com = Mock(return_value=True)
        worker._prestep_log = Mock()

        import serial.tools.list_ports
        ports = [SimpleNamespace(device="COM_MOCK", description="ISTJ USB Serial", vid=0x0483)]
        with patch.object(serial.tools.list_ports, "comports", return_value=ports), \
                patch("pyvisa.ResourceManager", return_value=MagicMock()), \
                patch("screens.equipment_self_check_screen.STM32RelayController.prepare_and_sync",
                      return_value={"status": readiness_status, "error": "empty SYNC"}) as sync, \
                patch("screens.equipment_self_check_screen._time.sleep"):
            result = worker._pre_step_ch3_and_sync("Microcontroller")
        return worker, result, sync

    def test_prestep_keeps_ch3_on(self):
        worker, result, sync = self._run_pre_step(["ON"])
        self.assertTrue(result)
        self.assertNotIn("resync_on_empty", sync.call_args.kwargs)
        worker.psu.worker_ch3_5v.assert_not_called()
        commands = [call.args[0] for call in worker.psu.psu_send_command.call_args_list]
        self.assertNotIn("OUTP CH3,OFF", commands)
        worker.psu.ensure_channel_off.assert_has_calls([call(1), call(2)])

    def test_prestep_does_not_accept_empty_sync_as_relay_readiness(self):
        _worker, result, _sync = self._run_pre_step(["ON"], readiness_status="CONTROLLER_UNAVAILABLE")
        self.assertFalse(result)

    def test_prestep_enables_ch3_without_off_when_state_is_off(self):
        worker, _result, _sync = self._run_pre_step(["OFF", "ON"])
        worker.psu.worker_ch3_5v.assert_called_once_with()
        commands = [call.args[0] for call in worker.psu.psu_send_command.call_args_list]
        self.assertNotIn("OUTP CH3,OFF", commands)

    def test_prestep_query_error_never_sends_ch3_off(self):
        worker, _result, _sync = self._run_pre_step([OSError("query failed"), "ON"])
        worker.psu.worker_ch3_5v.assert_not_called()
        commands = [call.args[0] for call in worker.psu.psu_send_command.call_args_list]
        self.assertNotIn("OUTP CH3,OFF", commands)

    def test_prestep_invalid_state_never_sends_ch3_off(self):
        worker, result, _sync = self._run_pre_step(["UNKNOWN", "UNKNOWN", "UNKNOWN"])
        self.assertFalse(result)
        worker.psu.worker_ch3_5v.assert_not_called()
        self.assertEqual(
            worker.psu.psu_inst.query.call_args_list,
            [call(":OUTP? CH3")] * 3,
        )
        commands = [call.args[0] for call in worker.psu.psu_send_command.call_args_list]
        self.assertNotIn("OUTP CH3,OFF", commands)

    def test_ch3_current_uses_explicit_channel_query_and_shared_lock(self):
        inst = MagicMock()
        import threading
        psu_lock = threading.Lock()

        def query(command):
            self.assertEqual(command, ":MEAS:CURR? CH3")
            return "0.42"

        inst.query.side_effect = query
        owner = SimpleNamespace(psu_inst=inst, psu_lock=psu_lock)
        result = check_current_ch3(owner=owner)
        self.assertEqual(result["value"], 0.42)
        inst.query.assert_called_once_with(":MEAS:CURR? CH3")
        inst.write.assert_not_called()

    def test_ch3_current_zero_is_valid_and_bad_readback_is_not_zero(self):
        inst = MagicMock()
        owner = SimpleNamespace(psu_inst=inst, psu_lock=__import__("threading").Lock())
        inst.query.return_value = "0.00"
        zero = check_current_ch3(owner=owner)
        self.assertEqual(zero["result"], "PASS")
        self.assertEqual(zero["value"], 0.0)

        inst.query.return_value = "not-a-number"
        invalid = check_current_ch3(owner=owner)
        self.assertEqual(invalid["result"], "FAIL")
        self.assertIsNone(invalid["value"])

    def test_core_relay_recovery_does_not_reconfigure_already_on_ch3(self):
        old_screen = STM32RelayController._active_screen
        instrument = MagicMock()
        psu = SimpleNamespace(
            psu_inst=instrument,
            psu_lock=__import__("threading").RLock(),
            psu_send_command=Mock(return_value="ON"),
            worker_ch3_5v=Mock(),
        )
        screen = SimpleNamespace(
            _relay_error_active=False,
            _skip_relay_reset_on_abort=False,
            _psu_ready_event=Event(),
            abort_event=Event(),
            psu=psu,
            log_signal=SimpleNamespace(emit=Mock()),
            _queue_popup=None,
        )
        screen._psu_ready_event.clear()
        def show_retry(_title, _message, _image, _buttons, _extra, callback=None):
            from PyQt5.QtWidgets import QDialog
            callback(QDialog.Accepted, None)
        screen._queue_popup = show_retry
        STM32RelayController._active_screen = screen
        try:
            with patch.object(STM32RelayController, "sync", side_effect=[False, True]), \
                    patch.object(STM32RelayController, "_last_sync_rx_empty", False), \
                    patch.object(STM32RelayController, "_ch3_is_on", return_value=False), \
                    patch("core.stm32_commands.time.sleep"):
                result = STM32RelayController._handle_relay_failure_smart("set_s01_on")
        finally:
            STM32RelayController._active_screen = old_screen
        self.assertEqual(result, "retry")
        psu.psu_send_command.assert_called_once_with("OUTP? CH3")
        psu.worker_ch3_5v.assert_not_called()

    def test_relay_recovery_for_all_self_tests_does_not_power_cycle_ch3(self):
        for module in (self_istj, self_psu, self_dmm):
            with self.subTest(module=module.__name__):
                command_name = next(iter(module._RELAY_CMD_MAP))
                screen = SimpleNamespace(
                    abort_event=Event(),
                    psu=SimpleNamespace(
                        set_channel_output=Mock(), worker_ch3_5v=Mock(),
                    ),
                )
                with patch.object(module.STM32RelayController,
                                  "send_with_retry_self_test", side_effect=[False, True]), \
                        patch.object(module, "_stm32_sync_wait") as sync, \
                        patch.object(module.time, "sleep"), redirect_stdout(io.StringIO()):
                    result = module._relay_send(screen, command_name, [])
                self.assertTrue(result)
                sync.assert_called_once_with(screen)
                screen.psu.set_channel_output.assert_not_called()
                screen.psu.worker_ch3_5v.assert_not_called()

    def test_abort_before_relay_recovery_does_not_start_sync_or_ch3_work(self):
        for module in (self_istj, self_psu, self_dmm):
            with self.subTest(module=module.__name__):
                command_name = next(iter(module._RELAY_CMD_MAP))
                screen = SimpleNamespace(
                    abort_event=Event(),
                    psu=SimpleNamespace(
                        set_channel_output=Mock(), worker_ch3_5v=Mock(),
                    ),
                )
                screen.abort_event.set()
                with patch.object(module.STM32RelayController,
                                  "send_with_retry_self_test", return_value=False), \
                        patch.object(module, "_stm32_sync_wait") as sync, \
                        redirect_stdout(io.StringIO()):
                    result = module._relay_send(screen, command_name, [])
                self.assertFalse(result)
                sync.assert_not_called()
                screen.psu.set_channel_output.assert_not_called()
                screen.psu.worker_ch3_5v.assert_not_called()

    def test_pairing_uses_a_fresh_baseline_for_each_relay(self):
        screen = SimpleNamespace(
            psu=object(),
            log_signal=SimpleNamespace(emit=Mock()),
        )
        writes = []
        gui_logs = []
        readings = iter((5.0, 200.0, 100.0, 150.0))
        screen.log_signal = SimpleNamespace(emit=lambda message, error: gui_logs.append((message, error)))
        terminal = io.StringIO()
        with redirect_stdout(terminal), patch.object(self_istj, "check_current_ch3",
                          side_effect=lambda **_kwargs: {"value": next(readings)}), \
                patch.object(self_istj.STM32RelayController,
                             "send_with_retry_self_test", return_value=True), \
                patch.object(self_istj, "write_self_test_excel",
                             side_effect=lambda cell, value: writes.append((cell, value))), \
                patch.object(self_istj, "read_apx_thd_freq", return_value={
                    "frequency": 1000.0, "thdn": 1.0, "result": "PASS",
                }), \
                patch.object(self_istj.time, "sleep"):
            result = self_istj._run_pairing_channel(
                screen, "S1/J7", self_istj.STM32RelayController.set_s01_on,
                self_istj.STM32RelayController.set_s01_off,
                self_istj.STM32RelayController.set_j07_on,
                self_istj.STM32RelayController.set_j07_off,
                1, 2, 1,
            )

        self.assertTrue(result)
        self.assertIn(("F1", "CONNECTED"), writes)
        self.assertIn(("F2", "CONNECTED"), writes)
        output = terminal.getvalue()
        self.assertIn("[ISTJ CURRENT] S1 | CH3 baseline: 5.00 A", output)
        self.assertIn("[ISTJ CURRENT] S1 | CH3 after ON: 200.00 A", output)
        self.assertIn("[ISTJ CURRENT] J7 | CH3 baseline: 100.00 A", output)
        self.assertIn("[ISTJ CURRENT] J7 | CH3 after ON: 150.00 A", output)
        self.assertFalse(any("CH3 current baseline" in msg or "CH3 current after ON" in msg
                             for msg, _error in gui_logs))
        self.assertTrue(any("S1 successfully set to UP position" in msg and not error
                            for msg, error in gui_logs))
        self.assertTrue(any("J7 successfully connected" in msg and not error
                            for msg, error in gui_logs))

    def test_invalid_ch3_current_stays_a_gui_error_and_is_not_printed_as_zero(self):
        screen = SimpleNamespace(
            psu=object(), log_signal=SimpleNamespace(emit=Mock()),
        )
        terminal = io.StringIO()
        with redirect_stdout(terminal), patch.object(
                self_istj, "check_current_ch3",
                return_value={"result": "FAIL", "value": None,
                              "observation": "Error: bad SCPI response"}):
            value = self_istj._read_ch3_current(screen, "J10", "baseline")
        self.assertIsNone(value)
        self.assertEqual(terminal.getvalue(), "")
        screen.log_signal.emit.assert_called_once()
        message, is_error = screen.log_signal.emit.call_args.args
        self.assertIn("J10 CH3 current baseline query failed", message)
        self.assertTrue(is_error)


if __name__ == "__main__":
    unittest.main()
