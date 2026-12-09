"""Regression tests for Single Test and Full Test PSU OCP lifecycle."""

import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from screens import full_test_screen, single_test_interface


class TestScreenOCPLifecycleTests(unittest.TestCase):
    SCREEN_TYPES = (
        (single_test_interface, single_test_interface.SingleTestScreen),
        (full_test_screen, full_test_screen.FullTestScreen),
    )

    def test_test_channels_arm_ocp_before_output_enable(self):
        for module, screen_type in self.SCREEN_TYPES:
            with self.subTest(screen=screen_type.__name__):
                commands = []
                screen = SimpleNamespace(
                    psu_send_command=commands.append,
                    channel_ocp_limits={},
                    _ocp_tripped_channels=set(),
                )

                screen_type._configure_and_enable_psu_channel(screen, 2, 12.0, 0.8)

                self.assertLess(
                    commands.index("SOUR2:CURR:PROT 1.0"),
                    commands.index("SOUR2:CURR:PROT:STAT ON"),
                )
                self.assertLess(
                    commands.index("SOUR2:CURR:PROT:STAT ON"),
                    commands.index("OUTP CH2,ON"),
                )
                self.assertEqual(screen.channel_ocp_limits, {2: 1.0})

    def test_startup_arms_ch3_ocp_even_when_ch3_is_already_on(self):
        for module, screen_type in self.SCREEN_TYPES:
            with self.subTest(screen=screen_type.__name__):
                instrument = MagicMock()
                instrument.query.return_value = "ON"
                lock = threading.RLock()
                screen = SimpleNamespace(
                    abort_event=threading.Event(),
                    voltage_monitor_thread=None,
                    voltage_stop_event=threading.Event(),
                    voltage_value=0.0,
                    current_value=0.0,
                    voltage_label_refresh_signal=SimpleNamespace(emit=MagicMock()),
                    instrument_registry=None,
                    psu_owner=None,
                    psu_inst=instrument,
                    psu_lock=lock,
                    rm=object(),
                    osc_conn=object(),
                    log_signal=SimpleNamespace(emit=MagicMock()),
                    _emit_startup_hardware_status=MagicMock(),
                )

                with (
                    patch("time.sleep"),
                    patch("devices.apx_analyzer.validate_registered_apx_session", return_value=(True, "")),
                    patch("psu.psu_transactions.validate_or_recover_psu_session", return_value=instrument),
                    patch("core.dmm_reader.validate_dmm_for_startup", return_value=True),
                    patch("devices.oscilloscope_connection.validate_oscilloscope_for_startup", return_value=True),
                    patch.object(module.STM32RelayController, "prepare_and_sync", return_value="SYNC_CONFIRMED"),
                ):
                    ok, message = screen_type._prepare_startup_hardware(screen)

                self.assertTrue(ok, message)
                writes = [call.args[0] for call in instrument.write.call_args_list]
                self.assertLess(writes.index("SOUR3:CURR:PROT 1.2"), writes.index("SOUR3:CURR:PROT:STAT ON"))
                self.assertIn("SOUR3:CURR:PROT:STAT ON", writes)
                self.assertNotIn("OUTP CH3,ON", writes)

    def test_abort_and_completion_shutdown_disable_ocp_after_outputs_off(self):
        for module, screen_type in self.SCREEN_TYPES:
            with self.subTest(screen=screen_type.__name__):
                events = []
                instrument = MagicMock()
                instrument.write.side_effect = lambda command: events.append(("write", command))
                instrument.query.side_effect = lambda command: events.append(("query", command)) or "OFF"
                lock = threading.RLock()
                owner = SimpleNamespace(psu_inst=instrument, psu_lock=lock)
                screen = SimpleNamespace(
                    psu_owner=owner,
                    psu_inst=instrument,
                    psu_lock=lock,
                    log_signal=SimpleNamespace(emit=MagicMock()),
                )

                result = screen_type._abort_shutdown_psu_ch1_ch2(
                    screen, "OCP lifecycle regression", command_off=True, verify_output=True,
                )

                self.assertTrue(result)
                for channel in (1, 2):
                    off_index = events.index(("write", f":OUTP CH{channel},OFF"))
                    ocp_off_index = events.index(("write", f"SOUR{channel}:CURR:PROT:STAT OFF"))
                    self.assertLess(off_index, ocp_off_index)
                self.assertFalse(any("CH3" in command for _kind, command in events))


if __name__ == "__main__":
    unittest.main()
