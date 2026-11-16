"""Mock-only checks for operator-routed Full/Single Test PSU status messages."""

import re
import inspect
import threading
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from screens import full_test_screen, single_test_interface


class OperatorPsuLogRoutingTests(unittest.TestCase):
    SCREEN_TYPES = (
        (full_test_screen, full_test_screen.FullTestScreen),
        (single_test_interface, single_test_interface.SingleTestScreen),
    )

    @staticmethod
    def _attach_command_adapter(screen):
        def command(scpi):
            return screen._psu_transaction(
                lambda inst: str(inst.query(scpi)).strip()
                if "?" in scpi else (inst.write(scpi) or "")
            )
        screen.psu_send_command = command

    def test_voltage_status_is_terminal_only_and_omits_scpi(self):
        for module, screen_type in self.SCREEN_TYPES:
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(log_signal=SimpleNamespace(emit=MagicMock()))
                instrument = MagicMock()
                instrument.query.side_effect = lambda command: (
                    "28" if command == "SOUR1:VOLT?" else "ON"
                )
                screen.psu_owner = None
                screen.psu_inst = instrument
                screen.psu_lock = threading.RLock()
                screen._psu_transaction = lambda operation: operation(instrument)
                self._attach_command_adapter(screen)
                output = StringIO()
                with patch.object(module.time, "sleep"), redirect_stdout(output):
                    self.assertTrue(screen_type.set_psu_voltage(screen, 28.0, 1))
                lines = output.getvalue().splitlines()
                self.assertEqual(len(lines), 1)
                self.assertRegex(lines[0], r"^\[\d{2}:\d{2}:\d{2}\] Power Supply set to 28V, CH1$")
                self.assertNotIn("SOUR:VOLT", output.getvalue())
                screen.log_signal.emit.assert_not_called()
                self.assertEqual(
                    [item.args[0] for item in instrument.write.call_args_list],
                    ["INST:NSEL 1", "SOUR1:VOLT 28.0"],
                )

    def test_ch1_voltage_and_output_statuses_route_once_in_command_order(self):
        for module, screen_type in self.SCREEN_TYPES:
            with self.subTest(screen=screen_type.__name__):
                events = []
                messages = []
                instrument = MagicMock()
                instrument.write.side_effect = lambda command: events.append(command)
                instrument.query.return_value = "ON"
                owner = SimpleNamespace(psu_inst=instrument, psu_lock=threading.RLock())
                screen = SimpleNamespace(
                    log_signal=SimpleNamespace(emit=lambda message, error=False: messages.append((message, error))),
                    psu_owner=owner, psu_inst=instrument, psu_lock=owner.psu_lock,
                    channel_ocp_limits={}, _ocp_tripped_channels=set(),
                    start_voltage_monitoring=MagicMock(),
                    operator_event=threading.Event(), current_channel=None,
                )
                screen._psu_transaction = screen_type._psu_transaction.__get__(screen)
                self._attach_command_adapter(screen)
                screen._configure_and_enable_psu_channel = screen_type._configure_and_enable_psu_channel.__get__(screen)
                output = StringIO()
                with patch.object(module.time, "sleep"), redirect_stdout(output):
                    screen_type.worker_channel_1(screen)
                self.assertEqual([message for message, _error in messages], [
                    "Power Supply set to 28V, CH1", "CH1 OUTPUT ON",
                ])
                self.assertEqual([error for _message, error in messages], [False, False])
                self.assertEqual(
                    [line.split("] ", 1)[1] for line in output.getvalue().splitlines()],
                    ["Power Supply set to 28V, CH1", "CH1 OUTPUT ON"],
                )
                self.assertEqual(events, [
                    "*CLS", "INST:NSEL 1", "SOUR1:VOLT 28.0", "SOUR1:CURR 2.6",
                    "SOUR1:CURR:PROT 2.8", "SOUR1:CURR:PROT:STAT ON", "OUTP CH1,ON",
                ])

    def test_separate_successful_ch1_operations_each_emit_one_pair(self):
        for module, screen_type in self.SCREEN_TYPES:
            with self.subTest(screen=screen_type.__name__):
                messages = []
                instrument = MagicMock()
                instrument.query.return_value = "ON"
                lock = threading.RLock()
                owner = SimpleNamespace(psu_inst=instrument, psu_lock=lock)
                screen = SimpleNamespace(
                    log_signal=SimpleNamespace(
                        emit=lambda message, error=False: messages.append((message, error))
                    ),
                    psu_owner=owner, psu_inst=instrument, psu_lock=lock,
                    channel_ocp_limits={}, _ocp_tripped_channels=set(),
                    start_voltage_monitoring=MagicMock(),
                    operator_event=threading.Event(), current_channel=None,
                )
                screen._psu_transaction = screen_type._psu_transaction.__get__(screen)
                self._attach_command_adapter(screen)
                screen._configure_and_enable_psu_channel = (
                    screen_type._configure_and_enable_psu_channel.__get__(screen)
                )
                output = StringIO()
                with patch.object(module.time, "sleep"), redirect_stdout(output):
                    screen_type.worker_channel_1(screen)
                    screen_type.worker_channel_1(screen)

                expected_pair = ["Power Supply set to 28V, CH1", "CH1 OUTPUT ON"]
                self.assertEqual(
                    [message for message, _error in messages], expected_pair * 2
                )
                self.assertEqual(
                    [line.split("] ", 1)[1] for line in output.getvalue().splitlines()],
                    expected_pair * 2,
                )
                self.assertEqual(
                    instrument.write.call_args_list.count(unittest.mock.call("OUTP CH1,ON")),
                    2,
                )

    def test_each_screen_connects_operator_log_slot_once(self):
        for module, screen_type in self.SCREEN_TYPES:
            with self.subTest(screen=screen_type.__name__):
                constructor = inspect.getsource(screen_type.__init__)
                self.assertEqual(constructor.count("self.log_signal.connect(self.append_log)"), 1)

    def test_failed_ch1_voltage_or_output_does_not_log_false_success(self):
        for module, screen_type in self.SCREEN_TYPES:
            for fail_command, expected in (
                ("SOUR1:VOLT 28.0", []),
                ("OUTP CH1,ON", ["Power Supply set to 28V, CH1"]),
            ):
                with self.subTest(screen=screen_type.__name__, fail=fail_command):
                    messages = []
                    instrument = MagicMock()
                    def write(command):
                        if command == fail_command:
                            raise OSError("mock command failure")
                    instrument.write.side_effect = write
                    lock = threading.RLock()
                    owner = SimpleNamespace(psu_inst=instrument, psu_lock=lock)
                    screen = SimpleNamespace(
                        psu_owner=owner, psu_inst=instrument, psu_lock=lock,
                        channel_ocp_limits={}, _ocp_tripped_channels=set(),
                        log_signal=SimpleNamespace(
                            emit=lambda message, error=False: messages.append((message, error))
                        ),
                    )
                    screen._psu_transaction = screen_type._psu_transaction.__get__(screen)
                    self._attach_command_adapter(screen)
                    screen._configure_and_enable_psu_channel = screen_type._configure_and_enable_psu_channel.__get__(screen)
                    with patch.object(module.time, "sleep"), redirect_stdout(StringIO()):
                        with self.assertRaises(OSError):
                            screen._configure_and_enable_psu_channel(1, 28.0, 2.6)
                    self.assertEqual([message for message, error in messages if not error], expected)
                    self.assertFalse(any(message == "CH1 OUTPUT ON" for message, _error in messages))

    def test_output_on_and_off_messages_are_terminal_only(self):
        for module, screen_type in self.SCREEN_TYPES:
            with self.subTest(screen=screen_type.__name__):
                stale_instrument = MagicMock(name="stale_psu")
                screen = SimpleNamespace(
                    log_signal=SimpleNamespace(emit=MagicMock()),
                    psu_inst=stale_instrument, psu_lock=threading.RLock(),
                    abort_event=threading.Event(), _psu_shutdown_in_progress=False,
                    _disconnect_in_progress=False, _psu_error_handled=False,
                    voltage_value=0.0, current_value=0.0,
                    update_voltage_label=MagicMock(),
                )
                authoritative = MagicMock(name="current_psu")
                authoritative.query.side_effect = ["ON", "ON", "ON", "OFF"]
                screen.psu_owner = SimpleNamespace(
                    psu_inst=authoritative, psu_lock=screen.psu_lock,
                )
                screen._psu_transaction = screen_type._psu_transaction.__get__(screen)
                self._attach_command_adapter(screen)
                screen._ensure_psu_channel_off = screen_type._ensure_psu_channel_off.__get__(screen)
                output = StringIO()
                with patch.object(module.time, "sleep"), redirect_stdout(output):
                    self.assertTrue(screen_type.turn_on_psu_output(screen, 3))
                    self.assertTrue(screen_type.turn_off_psu_output(screen, 3))
                self.assertEqual(
                    [line.split("] ", 1)[1] for line in output.getvalue().splitlines()],
                    ["CH3 OUTPUT ON", "CH3 OUTPUT OFF"],
                )
                self.assertTrue(all(re.match(r"^\[\d{2}:\d{2}:\d{2}\] ", line)
                                    for line in output.getvalue().splitlines()))
                screen.log_signal.emit.assert_not_called()
                stale_instrument.write.assert_not_called()
                self.assertEqual(
                    [c.args[0] for c in authoritative.write.call_args_list],
                    ["*CLS", "INST:NSEL 3", "OUTP CH3,ON", ":OUTP CH3,OFF"],
                )


if __name__ == "__main__":
    unittest.main()
