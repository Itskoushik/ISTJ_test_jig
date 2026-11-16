"""Mocked regression coverage for J67 relay method binding and PSU test flow."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

from core.stm32_commands import STM32RelayController
from tests import power_supply


class _NoWaitEvent:
    def clear(self):
        pass

    def wait(self, *_args, **_kwargs):
        return True


class J67RelayBindingTests(unittest.TestCase):
    def test_j67_off_classmethod_sends_existing_off_command(self):
        with patch.object(STM32RelayController, "send_and_validate", return_value=True) as send:
            self.assertTrue(STM32RelayController.set_j67_off())
        send.assert_called_once_with(0x53, 0x00)

    def test_j67_on_behavior_is_unchanged(self):
        with patch.object(STM32RelayController, "send_and_validate", return_value=True) as send:
            self.assertTrue(STM32RelayController.set_j67_on())
        send.assert_called_once_with(0x53, 0x01)

    def test_power_supply_norm_completes_j67_disconnect_stage(self):
        logs = []
        screen = SimpleNamespace(
            log_signal=SimpleNamespace(emit=lambda *args: logs.append(args)),
            operator_event=_NoWaitEvent(),
            show_popup_signal=SimpleNamespace(emit=MagicMock()),
            last_test_result="PASS",
            last_operator_response="YES",
            psu_inst=object(),
            check_abort=MagicMock(),
        )
        screen._psu_transaction = lambda operation: operation(screen.psu_inst)
        relay_commands = []

        def send_relay(relay):
            relay_commands.append(relay)
            return relay()

        with patch.object(power_supply, "set_ch1_ch2_scale_10v"), \
             patch.object(power_supply.time, "sleep"), \
             patch.object(power_supply.QApplication, "processEvents"), \
             patch.object(power_supply.STM32RelayController, "send_with_retry", side_effect=send_relay), \
             patch.object(STM32RelayController, "send_and_validate", return_value=True) as send, \
             patch.object(power_supply, "check_current_ch1", return_value={"value": 1.5, "result": "PASS"}), \
             patch.object(power_supply._dmm_module, "read_voltage", return_value={
                 "observation": "11.0 V", "result": "PASS",
             }), \
             patch.object(power_supply, "write_excel"), \
             patch.object(power_supply, "write_excel_dynamic"):
            power_supply.run_norm(screen)

        send.assert_has_calls([
            call(0x53, 0x01),
            call(0x53, 0x00),
        ], any_order=False)
        messages = [message for message, _error in logs]
        disconnect_index = messages.index("Disconnecting the JACK J67 from Multimeter +ve lead .")
        self.assertIn("J67 successfully Disconnected from Multimeter +ve lead", messages[disconnect_index + 1:])
        self.assertTrue(any(getattr(relay, "__name__", "") == "set_j67_off" for relay in relay_commands))


if __name__ == "__main__":
    unittest.main()
