"""Hardware-free regression tests for the DP832 Equipment Self Test SCPI paths."""

import unittest
import threading
import time
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import MagicMock, call, patch

from psu.psu_automation import PSUAutomation, PSUAutomationHost, PSULifecycleState
from psu.psu_helpers import turn_off_all_psu_channels, turn_on_psu_channel
from psu import automation as legacy_automation
from core.stm32_commands import STM32RelayController
from types import SimpleNamespace


class _Host(PSUAutomationHost):
    def __init__(self):
        self.messages = []

    def log(self, message, is_error=False):
        self.messages.append((message, is_error))

    def is_aborted(self):
        return False

    def request_operator_ack(self, title, message):
        raise AssertionError("unexpected operator prompt")

    def on_reconnect_failed(self):
        raise AssertionError("unexpected reconnect")


class PSUScpiRegressionTests(unittest.TestCase):
    def setUp(self):
        self.host = _Host()
        self.psu = PSUAutomation(self.host)
        self.psu.psu_inst = MagicMock()
        self.psu.psu_inst.query.return_value = "ON"

    def test_dp832_ch1_command_order_and_parameters(self):
        output = StringIO()
        with redirect_stdout(output):
            self.psu.worker_channel_1()
        self.assertEqual(
            [call.args[0] for call in self.psu.psu_inst.write.call_args_list],
            ["*CLS", "SOUR1:VOLT 28.0", "SOUR1:CURR 2.6",
             "SOUR1:CURR:PROT 2.8", "SOUR1:CURR:PROT:STAT ON", ":OUTP CH1,ON"],
        )
        self.assertEqual(self.host.messages, [])
        self.assertEqual(output.getvalue().splitlines(), [
            "[PSU CONFIG] Power Supply set to 28V, CH1",
            "[PSU OUTPUT] CH1 OUTPUT ON",
        ])
        self.psu.psu_inst.query.assert_called_once_with(":OUTP? CH1")

    def test_ch1_success_messages_require_voltage_and_output_commands(self):
        for fail_command, expected_terminal in (
            ("SOUR1:VOLT 28.0", []),
            (":OUTP CH1,ON", ["[PSU CONFIG] Power Supply set to 28V, CH1"]),
        ):
            with self.subTest(fail_command=fail_command):
                self.setUp()
                def write(command):
                    if command == fail_command:
                        raise OSError("mock write failure")
                self.psu.psu_inst.write.side_effect = write
                output = StringIO()
                with redirect_stdout(output):
                    with self.assertRaisesRegex(RuntimeError, "mock write failure"):
                        self.psu.configure_channel(1, 28.0, 2.6)
                self.assertEqual(self.host.messages, [])
                diagnostic_lines = [
                    line for line in output.getvalue().splitlines()
                    if line.startswith("[PSU CONFIG]") or line.startswith("[PSU OUTPUT]")
                ]
                self.assertEqual(diagnostic_lines, expected_terminal)

    def test_ch1_output_message_requires_verified_on_readback(self):
        self.psu.psu_inst.query.return_value = "OFF"
        output = StringIO()
        with redirect_stdout(output), self.assertRaisesRegex(RuntimeError, "did not verify ON"):
            self.psu.configure_channel(1, 28.0, 2.6)
        self.assertEqual(self.host.messages, [])
        self.assertEqual(output.getvalue().splitlines(), [
            "[PSU CONFIG] Power Supply set to 28V, CH1",
        ])

    def test_channel_configuration_fails_when_output_readback_is_off(self):
        self.psu.psu_inst.query.return_value = "OFF"
        with self.assertRaisesRegex(RuntimeError, "did not verify ON"):
            self.psu.configure_channel(2, 12.0, 2.0)

    def test_equipment_ch1_stage_settings_remain_explicit_and_unchanged(self):
        self.assertTrue(self.psu.configure_channel(1, 7.0, 1.0))
        self.assertEqual(
            [call.args[0] for call in self.psu.psu_inst.write.call_args_list],
            ["*CLS", "SOUR1:VOLT 7.0", "SOUR1:CURR 1.0",
             "SOUR1:CURR:PROT 1.2", "SOUR1:CURR:PROT:STAT ON", ":OUTP CH1,ON"],
        )
        self.assertNotIn("INST:NSEL 1", [
            call.args[0] for call in self.psu.psu_inst.write.call_args_list
        ])

    def test_output_change_reports_success_only_after_readback(self):
        self.psu.psu_inst.query.return_value = "ON"
        self.assertFalse(self.psu.set_channel_output(2, False))
        self.psu.psu_inst.query.assert_called_once_with(":OUTP? CH2")
        self.psu.psu_inst.query.return_value = "OFF"
        self.assertTrue(self.psu.set_channel_output(2, False))

    def test_owned_manager_is_closed_only_on_explicit_release(self):
        manager = MagicMock()
        handle = MagicMock()
        self.psu.rm = manager
        self.psu.psu_inst = handle
        self.psu._owns_resource_manager = True
        self.psu._resource_manager_owner = "PSUAutomation"

        self.assertTrue(self.psu.release_owned_session(manager_safe_to_close=True))

        handle.close.assert_called_once_with()
        manager.close.assert_called_once_with()
        self.assertEqual(self.psu.lifecycle_state, PSULifecycleState.DISCONNECTED)

    def test_owned_manager_is_retained_when_exclusivity_is_not_confirmed(self):
        manager = MagicMock()
        handle = MagicMock()
        self.psu.rm = manager
        self.psu.psu_inst = handle
        self.psu._owns_resource_manager = True
        self.psu._resource_manager_owner = "PSUAutomation"

        self.assertTrue(self.psu.release_owned_session())

        handle.close.assert_called_once_with()
        manager.close.assert_not_called()
        self.assertIs(self.psu.rm, manager)
        self.assertTrue(self.psu._owns_resource_manager)

    def test_missing_session_is_discovered_and_published(self):
        manager = MagicMock()
        handle = MagicMock()
        handle.resource_name = "USB0::0x1AB1::0x0E11::MOCK::INSTR"
        handle.query.return_value = "RIGOL TECHNOLOGIES,DP832,MOCK,1.0"
        manager.list_resources.return_value = (handle.resource_name,)
        manager.open_resource.return_value = handle
        published = []
        self.host.on_psu_session_replaced = lambda *args: (
            published.append(args) or "DeviceMonitor"
        )

        with patch("psu.psu_automation.pyvisa.ResourceManager", return_value=manager), \
                patch("psu.psu_helpers.time.sleep"):
            self.assertIs(self.psu.find_psu(), handle)

        self.assertEqual(len(published), 1)
        self.assertIs(published[0][0], handle)
        self.assertIs(published[0][1], manager)
        self.assertEqual(self.psu._resource_manager_owner, "DeviceMonitor")
        self.assertFalse(self.psu._owns_resource_manager)
        manager.close.assert_not_called()

    def test_channel_helper_uses_channel_select_then_explicit_source_and_output(self):
        self.assertTrue(turn_on_psu_channel(
            self.psu, 3, 5.0, 1.0,
        ))
        self.assertEqual(
            [call.args[0] for call in self.psu.psu_inst.write.call_args_list],
            ["SOUR3:VOLT 5.0", "SOUR3:CURR 1.0", ":OUTP CH3,ON"],
        )
        self.psu.psu_inst.query.assert_called_once_with(":OUTP? CH3")

    def test_legacy_automation_entry_points_fail_before_hardware_io(self):
        screen = MagicMock()
        for operation in (
            legacy_automation.worker_channel_1,
            legacy_automation.worker_ch2_28v,
            legacy_automation.worker_ch2_12v,
            legacy_automation.worker_ch2_5v,
            lambda target: legacy_automation.run_channel_sequence(target, 1),
        ):
            with self.assertRaisesRegex(RuntimeError, "unsupported"):
                operation(screen)
        screen.psu_send_command.assert_not_called()

    def test_forced_off_selects_each_channel_and_verifies_off(self):
        self.psu.psu_inst.query.return_value = "OFF\n"
        self.assertTrue(turn_off_all_psu_channels(
            self.psu,
        ))
        self.assertEqual(
            [call.args[0] for call in self.psu.psu_inst.write.call_args_list],
            ["INST:NSEL 1", "OUTP OFF", "INST:NSEL 2", "OUTP OFF", "INST:NSEL 3", "OUTP OFF"],
        )
        self.assertEqual(
            [call.args[0] for call in self.psu.psu_inst.query.call_args_list],
            ["OUTP?", "OUTP?", "OUTP?"],
        )

    def test_forced_off_fails_when_readback_stays_on(self):
        self.psu.psu_inst.query.return_value = "ON\n"
        self.assertFalse(turn_off_all_psu_channels(
            self.psu,
        ))

    def test_equipment_self_test_force_off_uses_explicit_channel_and_readback(self):
        self.psu.psu_inst.query.return_value = "OFF\n"
        self.assertTrue(self.psu.force_channel_off(3))
        self.assertEqual(
            [call.args[0] for call in self.psu.psu_inst.write.call_args_list],
            [],
        )
        self.psu.psu_inst.query.assert_called_once_with(":OUTP? CH3")

    def test_channel_already_off_is_verified_without_redundant_off_write(self):
        self.psu.psu_inst.query.return_value = "OFF"
        self.assertTrue(self.psu.ensure_channel_off(1))
        self.assertEqual(
            [call.args[0] for call in self.psu.psu_inst.write.call_args_list],
            [],
        )
        self.psu.psu_inst.query.assert_called_once_with(":OUTP? CH1")
        self.assertEqual(self.psu.last_operation.command, ":OUTP CH1,OFF")
        self.assertEqual(self.psu.last_operation.state, "COMPLETED")
        self.assertFalse(self.psu.last_operation.transmission_started)
        self.assertTrue(self.psu.last_operation.physical_state_verified)

    def test_channel_on_is_switched_off_and_readback_is_verified(self):
        self.psu.psu_inst.query.side_effect = ["ON", "OFF"]
        self.assertTrue(self.psu.ensure_channel_off(2))
        self.assertEqual(
            [call.args[0] for call in self.psu.psu_inst.write.call_args_list],
            [":OUTP CH2,OFF"],
        )
        self.assertEqual(
            [call.args[0] for call in self.psu.psu_inst.query.call_args_list],
            [":OUTP? CH2", ":OUTP? CH2"],
        )
        self.assertEqual(self.psu.last_operation.state, "COMPLETED")
        self.assertTrue(self.psu.last_operation.transmission_started)
        self.assertTrue(self.psu.last_operation.transport_call_returned)
        self.assertTrue(self.psu.last_operation.physical_state_verified)

    def test_unexpected_output_query_is_treated_as_unknown_and_forced_off(self):
        self.psu.psu_inst.query.side_effect = ["UNKNOWN", "OFF"]
        self.assertTrue(self.psu.ensure_channel_off(1))
        self.assertEqual(
            [call.args[0] for call in self.psu.psu_inst.write.call_args_list],
            [":OUTP CH1,OFF"],
        )

    def test_verified_channel_off_does_not_close_manager_or_other_sessions(self):
        self.psu.rm = MagicMock()
        self.psu._psu_resource_name = "USB::MOCK::PSU"
        unrelated = [MagicMock(name=name) for name in ("dmm", "scope", "apx", "istj")]
        self.psu.psu_inst.query.return_value = "OFF"

        self.assertTrue(self.psu.force_channel_off(1))

        self.psu.rm.close.assert_not_called()
        self.psu.psu_inst.close.assert_not_called()
        for handle in unrelated:
            handle.close.assert_not_called()

    def test_borrowed_session_preserves_manager_and_shared_lock_ownership(self):
        manager = MagicMock()
        shared_lock = MagicMock()
        handle = MagicMock()
        handle.resource_name = "USB::MOCK::BORROWED"

        self.assertTrue(self.psu.bind_session(
            handle, manager, owner="DeviceMonitor", io_lock=shared_lock,
        ))

        self.assertIs(self.psu.psu_inst, handle)
        self.assertIs(self.psu.rm, manager)
        self.assertIs(self.psu.psu_lock, shared_lock)
        self.assertEqual(self.psu.lifecycle_state, PSULifecycleState.READY)
        self.assertFalse(self.psu.release_owned_session())
        manager.close.assert_not_called()
        handle.close.assert_not_called()

    def test_operator_ack_without_off_readback_does_not_report_success(self):
        self.host.request_operator_ack = MagicMock()
        with patch.object(self.psu, "force_channel_off", side_effect=[False, False]):
            self.assertFalse(self.psu.ensure_channel_off(2))
        self.host.request_operator_ack.assert_called_once()

    def test_failed_targeted_recovery_does_not_scan_other_visa_resources(self):
        old = self.psu.psu_inst
        old.resource_name = "USB0::0x1AB1::0x0E11::PSU::INSTR"
        old.query.side_effect = OSError("VISA I/O error")
        manager = MagicMock()
        manager.list_resources.return_value = (
            "USB0::0x1AB1::0x0C94::DMM::INSTR",
            old.resource_name,
        )
        self.psu.rm = manager
        self.psu._psu_resource_name = old.resource_name

        with patch("psu.psu_automation.find_psu_specific", return_value=None) as targeted:
            self.assertFalse(self.psu.force_channel_off(1))

        targeted.assert_called_once_with(old.resource_name, self.psu)
        manager.open_resource.assert_not_called()
        manager.list_resources.assert_not_called()
        old.close.assert_called_once_with()
        manager.close.assert_not_called()
        self.assertIsNone(self.psu.psu_inst)

    def test_abort_while_waiting_for_recovery_prevents_psu_command(self):
        from core.test_abort import TestAbortRequested
        self.psu._psu_ready_event.clear()
        self.host.is_aborted = lambda: True
        with self.assertRaises(TestAbortRequested):
            self.psu.psu_send_command("OUTP ON")
        self.psu.psu_inst.write.assert_not_called()

    def test_transport_error_retries_read_only_query_on_host_replacement_session(self):
        stale = self.psu.psu_inst
        stale.resource_name = "USB::MOCK::DP832"
        stale.query.side_effect = OSError("VI_ERROR_IO: USBTMC removed")
        replacement = MagicMock()
        replacement.resource_name = stale.resource_name
        replacement.query.return_value = "ON"
        recovered = []

        def recover(old, error):
            recovered.append((old, error))
            self.psu.bind_session(replacement, MagicMock(), owner="DeviceMonitor", io_lock=self.psu.psu_lock)
            return True

        self.host.recover_psu_session = recover
        with patch.object(self.psu, "_background_reconnect") as private_reconnect:
            self.assertEqual(self.psu.psu_send_command(":OUTP? CH1"), "ON")
        self.assertEqual(len(recovered), 1)
        self.assertIs(recovered[0][0], stale)
        stale.query.assert_called_once_with(":OUTP? CH1")
        replacement.query.assert_called_once_with(":OUTP? CH1")
        private_reconnect.assert_not_called()

    def test_ambiguous_output_write_readback_avoids_duplicate_command(self):
        stale = self.psu.psu_inst
        stale.resource_name = "USB::MOCK::DP832"
        stale.write.side_effect = OSError("VI_ERROR_IO: USBTMC removed")
        replacement = MagicMock()
        replacement.resource_name = stale.resource_name
        replacement.query.return_value = "OFF"
        self.host.recover_psu_session = lambda old, error: (
            self.psu.bind_session(replacement, MagicMock(), owner="DeviceMonitor", io_lock=self.psu.psu_lock)
            and True
        )

        self.assertEqual(self.psu.psu_send_command(":OUTP CH1,OFF"), "")
        stale.write.assert_called_once_with(":OUTP CH1,OFF")
        replacement.query.assert_called_once_with(":OUTP? CH1")
        replacement.write.assert_not_called()

    def test_ambiguous_output_write_replays_only_after_readback_proves_state_differs(self):
        stale = self.psu.psu_inst
        stale.resource_name = "USB::MOCK::DP832"
        stale.write.side_effect = OSError("VI_ERROR_IO: USBTMC removed")
        replacement = MagicMock()
        replacement.resource_name = stale.resource_name
        replacement.query.side_effect = ["OFF", "ON"]
        interrupted = []
        def recover(old, error):
            interrupted.append(self.psu.active_operation)
            self.assertEqual(self.psu.active_operation.state, "RECOVERING")
            self.psu.bind_session(
                replacement, MagicMock(), owner="DeviceMonitor", io_lock=self.psu.psu_lock,
            )
            return True
        self.host.recover_psu_session = recover

        self.assertEqual(self.psu.psu_send_command(":OUTP CH1,ON"), "")
        self.assertEqual(replacement.query.call_args_list, [
            call(":OUTP? CH1"), call(":OUTP? CH1"),
        ])
        replacement.write.assert_called_once_with(":OUTP CH1,ON")
        operation = self.psu.last_operation
        self.assertEqual(operation.command, ":OUTP CH1,ON")
        self.assertEqual(operation.state, "COMPLETED")
        self.assertTrue(operation.transmission_started)
        self.assertTrue(operation.physical_state_verified)
        self.assertIn("INTERRUPTED", operation.history)
        self.assertIn("RECOVERING", operation.history)
        self.assertIn("READY_TO_RESUME", operation.history)
        self.assertEqual(interrupted, [operation])

    def test_recovery_turns_ch1_and_ch2_off_only_after_state_readback(self):
        for channel in (1, 2):
            with self.subTest(channel=channel):
                self.setUp()
                stale = self.psu.psu_inst
                stale.resource_name = f"USB::MOCK::DP832::{channel}"
                stale.write.side_effect = OSError("VI_ERROR_IO: USBTMC removed")
                replacement = MagicMock()
                replacement.resource_name = stale.resource_name
                replacement.query.side_effect = ["ON", "OFF"]

                def recover(_old, _error):
                    self.psu.bind_session(
                        replacement, MagicMock(), owner="DeviceMonitor",
                        io_lock=self.psu.psu_lock,
                    )
                    return True
                self.host.recover_psu_session = recover

                command = f":OUTP CH{channel},OFF"
                self.assertEqual(self.psu.psu_send_command(command), "")
                self.assertEqual(replacement.write.call_args_list, [call(command)])
                self.assertEqual(replacement.query.call_args_list, [
                    call(f":OUTP? CH{channel}"), call(f":OUTP? CH{channel}"),
                ])
                self.assertTrue(self.psu.last_operation.physical_state_verified)
                self.assertEqual(self.psu.last_operation.state, "COMPLETED")

    def test_interrupted_setpoint_is_read_back_before_and_after_safe_replay(self):
        stale = self.psu.psu_inst
        stale.resource_name = "USB::MOCK::DP832"
        stale.write.side_effect = OSError("VI_ERROR_IO: USBTMC removed")
        replacement = MagicMock()
        replacement.resource_name = stale.resource_name
        replacement.query.side_effect = ["5.0", "7.0"]

        def recover(_old, _error):
            self.psu.bind_session(
                replacement, MagicMock(), owner="DeviceMonitor", io_lock=self.psu.psu_lock,
            )
            return True
        self.host.recover_psu_session = recover

        self.assertEqual(self.psu.psu_send_command("SOUR1:VOLT 7.0"), "")
        replacement.write.assert_called_once_with("SOUR1:VOLT 7.0")
        self.assertEqual(replacement.query.call_args_list, [
            call("SOUR1:VOLT?"), call("SOUR1:VOLT?"),
        ])
        self.assertTrue(self.psu.last_operation.physical_state_verified)

    def test_abort_while_waiting_for_psu_io_lock_prevents_command(self):
        from core.test_abort import TestAbortRequested
        abort = threading.Event()
        self.host.is_aborted = abort.is_set
        result = []
        self.psu.psu_lock.acquire()
        try:
            thread = threading.Thread(
                target=lambda: self._capture_abort(result, TestAbortRequested)
            )
            thread.start()
            time.sleep(0.15)
            abort.set()
            thread.join(1)
            self.assertFalse(thread.is_alive())
        finally:
            self.psu.psu_lock.release()
        self.assertEqual(result, [TestAbortRequested])
        self.psu.psu_inst.write.assert_not_called()

    def _capture_abort(self, result, abort_type):
        try:
            self.psu.psu_send_command("OUTP ON")
        except abort_type:
            result.append(abort_type)

    def test_recovery_retires_only_stale_psu_and_keeps_manager(self):
        old = self.psu.psu_inst
        old.query.side_effect = [OSError("VISA I/O error")]
        old.resource_name = "USB::MOCK::PSU"
        replacement = MagicMock()
        replacement.resource_name = old.resource_name
        replacement.query.return_value = "OFF"
        manager = MagicMock()
        self.psu.rm = manager
        self.psu._psu_resource_name = old.resource_name

        with patch("psu.psu_automation.find_psu_specific", return_value=replacement) as targeted:
            self.assertTrue(self.psu.force_channel_off(2))

        targeted.assert_called_once_with(old.resource_name, self.psu)
        manager.list_resources.assert_not_called()
        old.close.assert_called_once_with()
        manager.close.assert_not_called()
        replacement.query.assert_called_once_with(":OUTP? CH2")
        self.assertIs(self.psu.psu_inst, replacement)

    def test_background_recovery_targets_psu_and_restores_verified_ch3(self):
        old = self.psu.psu_inst
        old.resource_name = "USB::MOCK::PSU"
        replacement = MagicMock()
        replacement.resource_name = old.resource_name
        replacement.query.return_value = "ON"
        manager = MagicMock()
        self.psu.rm = manager
        self.psu._psu_resource_name = old.resource_name
        published = []
        self.host.on_psu_session_replaced = lambda *args: published.append(args)
        self.host.request_operator_ack = MagicMock()

        with patch("psu.psu_automation.find_psu_specific", return_value=replacement) as targeted, \
                patch("psu.psu_automation.STM32RelayController.send_with_retry", return_value=True), \
                patch("psu.psu_automation.time.sleep"):
            self.psu._background_reconnect(max_attempts=1, delay=0)

        targeted.assert_called_once_with(old.resource_name, self.psu)
        manager.list_resources.assert_not_called()
        old.close.assert_called_once_with()
        manager.close.assert_not_called()
        self.assertIs(self.psu.psu_inst, replacement)
        self.assertEqual(len(published), 1)
        self.assertIn(unittest.mock.call(":OUTP? CH3"), replacement.query.call_args_list)
        writes = [call.args[0] for call in replacement.write.call_args_list]
        self.assertIn(":SOUR3:VOLT 5.0", writes)
        self.assertIn(":SOUR3:CURR 1.0", writes)
        self.assertIn(":OUTP CH3,ON", writes)
        self.assertNotIn("OUTP ON", writes)
        self.assertEqual(self.psu.lifecycle_state, PSULifecycleState.READY)

    def test_relay_recovery_uses_saved_psu_address_and_shared_manager(self):
        old = self.psu.psu_inst
        old.resource_name = "USB::MOCK::PSU"
        self.psu._psu_resource_name = old.resource_name
        manager = MagicMock()
        self.psu.rm = manager
        replacement = MagicMock()
        replacement.resource_name = old.resource_name
        self.host.on_psu_session_replaced = MagicMock(return_value="DeviceMonitor")
        screen = SimpleNamespace(psu=self.psu, abort_event=threading.Event())

        with patch("psu.psu_helpers.find_psu_specific", return_value=replacement) as targeted, \
                patch("psu.psu_automation.find_psu") as scanner, \
                patch("core.stm32_commands.time.sleep"):
            self.assertTrue(
                STM32RelayController._reconnect_psu_for_relay_recovery_self_test(
                    screen, max_attempts=1, delay=0,
                )
            )

        targeted.assert_called_once_with(old.resource_name, self.psu)
        scanner.assert_not_called()
        manager.list_resources.assert_not_called()
        manager.close.assert_not_called()
        old.close.assert_called_once_with()
        self.assertIs(self.psu.psu_inst, replacement)
        self.host.on_psu_session_replaced.assert_called_once()

    def test_scpi_command_error_propagates_instead_of_becoming_empty_success(self):
        self.psu.psu_inst.write.side_effect = ValueError("Undefined header")
        with self.assertRaisesRegex(RuntimeError, "PSU rejected command"):
            self.psu.psu_send_command("OUTP INVALID")

    def test_measurement_query_response_is_returned_for_numeric_parsing(self):
        self.psu.psu_inst.query.return_value = "4.987\n"
        self.assertEqual(self.psu.psu_send_command("MEAS:VOLT? CH3"), "4.987")
        self.psu.psu_inst.query.assert_called_once_with("MEAS:VOLT? CH3")

    def test_abort_does_not_send_a_pending_psu_command(self):
        from core.test_abort import TestAbortRequested

        self.host.is_aborted = lambda: True
        with self.assertRaises(TestAbortRequested):
            self.psu.psu_send_command("OUTP ON")
        self.psu.psu_inst.write.assert_not_called()


if __name__ == "__main__":
    unittest.main()
