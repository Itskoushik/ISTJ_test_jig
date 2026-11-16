"""Mock-only regression coverage for Run All DMM lifecycle coordination."""

import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PyQt5.QtWidgets import QApplication

from core import dmm_reader
from devices.device_listeners import DMMListener
from devices.device_monitor import DeviceMonitor
from devices.device_types import DeviceType
from devices.instrument_registry import InstrumentRegistry
from screens.single_test_interface import SingleTestScreen
from screens.full_test_screen import FullTestScreen


class Signal:
    def __init__(self):
        self.items = []

    def emit(self, *args):
        self.items.append(args)


class DmmRunAllLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        dmm_reader._operation_context.transaction_session = None
        dmm_reader._operation_context.diagnostic_started = False
        self.registry = InstrumentRegistry()
        self.monitor = DeviceMonitor()
        self.monitor.registry = self.registry
        self.handle = MagicMock()
        self.handle.resource_name = "USB::MOCK::DMM"
        self.registry.publish("dmm", self.handle, identity="RIGOL,DM", io_lock=dmm_reader._dmm_lock)
        self.worker = SimpleNamespace(
            dmm_connection=self.handle,
            device_status={"DMM (Digital Multimeter)": True},
        )
        self.monitor._worker = self.worker
        self.screen = SimpleNamespace(
            abort_event=threading.Event(), log_signal=Signal(),
            _current_device_name="DMM", _queue_popup=MagicMock(),
        )
        dmm_reader.bind_run_all_session(
            lambda: self.registry.get("dmm"),
            self.monitor.publish_run_all_dmm_session,
            self.monitor.dmm_listener_diagnostics,
        )

    def tearDown(self):
        for listener in tuple(self.monitor._listeners):
            listener.stop()
            listener.wait(1500)
        self.monitor._listeners.clear()
        if self.monitor._reconnect_timer.isActive():
            self.monitor._reconnect_timer.stop()
        dmm_reader.unbind_run_all_session()

    def test_voltage_unit_parser_supports_units_numbers_and_scientific_notation(self):
        cases = (
            ("500mV", 0.5),
            ("0.5V", 0.5),
            ("0.5v", 0.5),
            ("500MV", 0.5),
            ("1.25kV", 1250.0),
            (5, 5.0),
            ("-1.21e1V", -12.1),
            ("5e-1", 0.5),
        )
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertAlmostEqual(dmm_reader._to_volts(value), expected)
        self.assertIsNone(dmm_reader._to_volts(None))

    def test_voltage_unit_parser_rejects_malformed_and_nonfinite_values(self):
        for value in ("", "12VV", "1.2.3V", "abc", "NaN", "inf", "1e999V"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    dmm_reader._to_volts(value)

    def test_self_test_voltage_rejects_malformed_and_nonfinite_measurements(self):
        for raw in ("not-a-voltage", "NaN", "inf", "-inf", "1e999"):
            with self.subTest(raw=raw):
                self.screen.log_signal.items.clear()
                with patch.object(
                    dmm_reader, "execute_dmm_operation_for_self_test", return_value=raw
                ) as execute:
                    result = dmm_reader.read_voltage_for_self_test(
                        self.screen, "DMM Voltage Check"
                    )
                self.assertEqual(result, {
                    "value": 0, "observation": "READ ERROR", "result": "FAIL",
                })
                self.assertEqual(self.screen.log_signal.items[-1][0],
                                 "DMM reading failed (DMM Voltage Check); see terminal diagnostics.")
                execute.assert_called_once()

    def test_self_test_resistance_rejects_nonfinite_measurements(self):
        for raw in ("NaN", "inf", "-inf", "not-a-resistance"):
            with self.subTest(raw=raw):
                with patch.object(
                    dmm_reader, "execute_dmm_operation_for_self_test", return_value=raw
                ):
                    result = dmm_reader.read_resistance_for_self_test(
                        self.screen, "DMM Resistance Check", min_val=90, max_val=110
                    )
                self.assertEqual(result, {
                    "value": 0, "observation": "READ ERROR", "result": "FAIL",
                })
                self.assertEqual(self.screen.log_signal.items[-1][0],
                                 "DMM reading failed (DMM Resistance Check); see terminal diagnostics.")

    def test_invalid_voltage_limit_returns_controlled_failure(self):
        with patch.object(
            dmm_reader, "execute_dmm_operation_for_self_test", return_value="0.5"
        ) as execute:
            result = dmm_reader.read_voltage_for_self_test(
                self.screen, "DMM Voltage Check", min_val="500mVV", max_val="1V"
            )
        self.assertEqual(result, {
            "value": 0, "observation": "READ ERROR", "result": "FAIL",
        })
        self.assertEqual(self.screen.log_signal.items[-1][0],
                         "DMM reading failed (DMM Voltage Check); see terminal diagnostics.")
        execute.assert_called_once()

    def test_self_test_voltage_accepts_millivolt_limits_and_checks_range(self):
        with patch.object(
            dmm_reader, "execute_dmm_operation_for_self_test", return_value="5e-1"
        ):
            passed = dmm_reader.read_voltage_for_self_test(
                self.screen, "DMM Voltage Check", min_val="500mV", max_val="0.5V"
            )
            failed = dmm_reader.read_voltage_for_self_test(
                self.screen, "DMM Voltage Check", min_val="501mV", max_val="1V"
            )
        self.assertEqual(passed["result"], "PASS")
        self.assertEqual(passed["value"], 0.5)
        self.assertEqual(failed["result"], "FAIL")
        self.assertEqual(failed["value"], 0.5)

    def test_voltage_and_resistance_send_cls_before_function_and_measurement(self):
        self.handle.query.side_effect = ["0.5", "100.0"]
        with patch.object(dmm_reader.time, "sleep"):
            voltage = dmm_reader.read_voltage_for_self_test(
                self.screen, "Voltage", min_val="0.4V", max_val="0.6V",
            )
            resistance = dmm_reader.read_resistance_for_self_test(
                self.screen, "Resistance", min_val=90, max_val=110,
            )

        self.assertEqual(voltage["result"], "PASS")
        self.assertEqual(resistance["result"], "PASS")
        self.assertEqual(self.handle.mock_calls, [
            unittest.mock.call.write("*CLS"),
            unittest.mock.call.write(":FUNCtion:VOLTage:DC"),
            unittest.mock.call.query(":MEASure:VOLTage:DC?"),
            unittest.mock.call.write("*CLS"),
            unittest.mock.call.write(":FUNCtion:RESistance"),
            unittest.mock.call.query(":MEASure:RESistance?"),
        ])

    def test_measurement_cls_transport_failure_recovers_and_retries_read(self):
        manager = MagicMock()
        resource = "USB0::0x1AB1::0x0C94::MOCK-DMM::INSTR"
        self.handle.resource_name = resource
        replacement = MagicMock(resource_name=resource)
        replacement.query.side_effect = [
            "RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0",
            "RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0",
            "RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0",
            "0.5",
        ]
        manager.list_resources.return_value = (resource,)
        manager.open_resource.return_value = replacement
        self.registry.publish(
            "dmm", self.handle, identity="RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0",
            resource_manager=manager, io_lock=dmm_reader._dmm_lock,
        )
        transport_error = OSError("VI_ERROR_IO")
        self.handle.write.side_effect = transport_error

        def retry_popup(_title, _message, _image, buttons, _timer, callback):
            self.assertEqual(buttons, "retry_abort")
            callback(1, None)

        self.screen._queue_popup = retry_popup

        with patch.object(dmm_reader.time, "sleep"), patch.object(
                dmm_reader, "_dmm_diagnostic") as diagnostic:
            result = dmm_reader.read_voltage_for_self_test(
                self.screen, "Voltage", min_val="0.4V", max_val="0.6V",
            )

        self.assertEqual(result["result"], "PASS")
        self.assertIs(self.registry.get("dmm").handle, replacement)
        self.assertEqual(self.handle.write.call_args_list, [
            unittest.mock.call("*CLS"),
        ])
        self.handle.close.assert_called_once_with()
        self.assertEqual(replacement.write.call_args_list, [
            unittest.mock.call("*CLS"),
            unittest.mock.call("*CLS"),
            unittest.mock.call(":FUNCtion:VOLTage:DC"),
        ])
        self.assertEqual(replacement.query.call_args_list[-1],
                         unittest.mock.call(":MEASure:VOLTage:DC?"))
        manager.open_resource.assert_called_once_with(resource)
        manager.list_resources.assert_called_once_with()
        self.assertTrue(any(
            call.args[1] == "write *CLS before voltage measurement"
            and call.args[2] is transport_error
            for call in diagnostic.call_args_list
        ))

    def test_measurement_failure_is_not_followed_by_status_clear(self):
        failure = RuntimeError("instrument measurement error")
        self.handle.query.side_effect = failure

        with patch.object(dmm_reader.time, "sleep"), self.assertRaisesRegex(
                RuntimeError, "instrument measurement error"):
            dmm_reader.execute_dmm_operation(
                self.screen, dmm_reader._raw_voltage_query,
            )

        self.assertEqual(self.handle.write.call_args_list, [
            unittest.mock.call(":FUNCtion:VOLTage:DC"),
        ])
        self.handle.query.assert_called_once_with(":MEASure:VOLTage:DC?")

    def test_normal_measurements_and_tuning_live_reads_do_not_clear_status(self):
        self.handle.query.side_effect = ["1.25", "100.0", "1.5", "200.0"]
        with patch.object(dmm_reader.time, "sleep"):
            dmm_reader.read_voltage(self.screen)
            dmm_reader.read_resistance(self.screen)

        self.assertEqual(self.handle.write.call_args_list, [
            unittest.mock.call(":FUNCtion:VOLTage:DC"),
            unittest.mock.call(":FUNCtion:RESistance"),
        ])

        from core import tuning_workflow
        with patch.object(dmm_reader, "_dmm", self.handle), \
                patch.object(dmm_reader.time, "sleep"):
            self.assertEqual(tuning_workflow._live_read_dmm("voltage", self.screen), 1.5)
            self.assertEqual(tuning_workflow._live_read_dmm("resistance", self.screen), 200.0)

        self.assertEqual(self.handle.write.call_args_list, [
            unittest.mock.call(":FUNCtion:VOLTage:DC"),
            unittest.mock.call(":FUNCtion:RESistance"),
            unittest.mock.call(":FUNCtion:VOLTage:DC"),
            unittest.mock.call(":FUNCtion:RESistance"),
        ])

    def test_voltage_and_resistance_use_registered_handle_without_reopening(self):
        self.handle.query.side_effect = ["1.25", "100.0"]
        with patch.object(dmm_reader.time, "sleep") as sleep, \
                patch.object(dmm_reader._pyvisa, "ResourceManager") as resource_manager:
            voltage = dmm_reader.read_voltage_for_self_test(self.screen)
            resistance = dmm_reader.read_resistance_for_self_test(self.screen)
        self.assertEqual(voltage["value"], 1.25)
        self.assertEqual(resistance["value"], 100.0)
        self.assertEqual(self.handle.write.call_args_list, [
            unittest.mock.call("*CLS"),
            unittest.mock.call(":FUNCtion:VOLTage:DC"),
            unittest.mock.call("*CLS"),
            unittest.mock.call(":FUNCtion:RESistance"),
        ])
        self.assertEqual(sleep.call_args_list, [unittest.mock.call(0.25)] * 2)
        resource_manager.assert_not_called()
        self.assertIs(dmm_reader._current_dmm_locked(), self.handle)

    def test_listener_and_measurement_share_io_lock(self):
        lock_requested = threading.Event()
        query_started = threading.Event()
        shared_lock = threading.Lock()

        class ObservedLock:
            def __enter__(self):
                lock_requested.set()
                shared_lock.acquire()

            def __exit__(self, *_args):
                shared_lock.release()

        self.handle.query.side_effect = lambda _command: (
            query_started.set() or "RIGOL,DM3068"
        )
        listener = DMMListener(
            self.handle, ObservedLock(),
            session_provider=lambda: self.registry.get("dmm"),
        )
        # Keep the listener's settle/poll interval intact in production while
        # making this thread's shutdown deterministic in the unit test.
        listener.msleep = lambda _milliseconds: threading.Event().wait(0.001)
        shared_lock.acquire()
        listener.start()
        try:
            self.assertTrue(lock_requested.wait(2))
            self.handle.query.assert_not_called()
        finally:
            shared_lock.release()
        self.assertTrue(query_started.wait(2))
        listener.stop()
        listener.wait(1500)
        self.assertFalse(listener.isRunning())

    def test_listener_cannot_interleave_with_cls_function_measurement_transaction(self):
        measurement_started = threading.Event()
        finish_measurement = threading.Event()
        listener_query_started = threading.Event()
        result = []

        def query(command):
            if command == ":MEASure:VOLTage:DC?":
                measurement_started.set()
                self.assertTrue(finish_measurement.wait(2))
                return "1.25"
            if command == "*IDN?":
                listener_query_started.set()
                return "RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0"
            raise AssertionError(f"Unexpected DMM query: {command}")

        self.handle.query.side_effect = query
        measurement = threading.Thread(target=lambda: result.append(
            dmm_reader.read_voltage_for_self_test(
                self.screen, "Voltage", min_val="1V", max_val="2V",
            )
        ))
        measurement.start()
        self.assertTrue(measurement_started.wait(2))

        listener = self.monitor._new_dmm_listener(self.handle)
        listener.msleep = lambda _milliseconds: threading.Event().wait(0.001)
        listener.start()
        try:
            self.assertFalse(listener_query_started.wait(0.05))
            self.assertEqual(self.handle.mock_calls, [
                unittest.mock.call.write("*CLS"),
                unittest.mock.call.write(":FUNCtion:VOLTage:DC"),
                unittest.mock.call.query(":MEASure:VOLTage:DC?"),
            ])
        finally:
            finish_measurement.set()
            measurement.join(2)
            listener.stop()
            listener.wait(1500)

        self.assertFalse(measurement.is_alive())
        self.assertTrue(listener_query_started.is_set())
        self.assertEqual(result[0]["result"], "PASS")
        self.assertEqual(self.handle.mock_calls, [
            unittest.mock.call.write("*CLS"),
            unittest.mock.call.write(":FUNCtion:VOLTage:DC"),
            unittest.mock.call.query(":MEASure:VOLTage:DC?"),
            unittest.mock.call.query("*IDN?"),
        ])

    def test_validated_replacement_updates_registry_worker_and_reader(self):
        candidate = MagicMock()
        candidate.resource_name = "USB::MOCK::REPLACEMENT"
        rm = MagicMock()
        exact_resource = "USB0::0x1AB1::0x0C94::DM3O273902020::0::INSTR"
        self.handle.resource_name = exact_resource
        rm.list_resources.return_value = (exact_resource,)
        rm.open_resource.return_value = candidate
        candidate.query.return_value = "RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0"
        candidate.resource_name = exact_resource
        candidate.timeout = 3000
        self.registry.publish("dmm", self.handle, identity="RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0",
                              resource_manager=rm, io_lock=dmm_reader._dmm_lock)
        generation = self.registry.get("dmm").generation
        with patch.object(dmm_reader._pyvisa, "ResourceManager", return_value=rm):
            self.assertTrue(dmm_reader._selftest_discover_rigol_usb(
                self.screen, expected_generation=generation,
            ))
        session = self.registry.get("dmm")
        self.assertIs(session.handle, candidate)
        self.assertTrue(session.connected)
        self.assertIs(self.worker.dmm_connection, candidate)
        self.assertIs(dmm_reader._dmm, candidate)
        self.assertEqual(session.identity, "RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0")
        rm.open_resource.assert_called_once_with(exact_resource)
        rm.list_resources.assert_called_once_with()
        self.assertIs(session.resource_manager, rm)
        rm.close.assert_not_called()
        self.assertFalse(any("DMM DIAG" in item[0] for item in self.screen.log_signal.items))
        self.assertFalse(any("Candidate validated and published" in item[0]
                             for item in self.screen.log_signal.items))
        self.assertEqual(candidate.mock_calls[:2], [
            unittest.mock.call.write("*CLS"),
            unittest.mock.call.query("*IDN?"),
        ])

    def test_run_all_candidate_cls_failure_closes_candidate_without_publication(self):
        manager = MagicMock()
        self.handle.resource_name = "USB0::0x1AB1::0x0C94::SERIAL::INSTR"
        self.registry.publish(
            "dmm", self.handle,
            identity="RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0",
            resource_manager=manager,
            io_lock=dmm_reader._dmm_lock,
        )
        dmm_reader._close_dmm_handle()
        generation = self.registry.get("dmm").generation
        candidate = MagicMock()
        candidate.resource_name = "USB0::0x1AB1::0x0C94::SERIAL::INSTR"
        candidate.write.side_effect = OSError("VI_ERROR_IO during *CLS")
        manager.list_resources.return_value = (candidate.resource_name,)
        manager.open_resource.return_value = candidate

        with patch.object(dmm_reader._pyvisa, "ResourceManager") as new_manager:
            self.assertFalse(dmm_reader._selftest_discover_rigol_usb(
                self.screen, expected_generation=generation,
            ))

        new_manager.assert_not_called()
        candidate.query.assert_not_called()
        candidate.close.assert_called_once_with()
        session = self.registry.get("dmm")
        self.assertFalse(session.connected)
        self.assertIsNone(session.handle)
        self.assertIsNone(self.worker.dmm_connection)

    def test_run_all_dmm_recovery_preserves_reused_resource_manager_owner(self):
        manager = MagicMock()
        current = self.registry.publish(
            "dmm", self.handle,
            resource_name="USB::MOCK::DMM",
            identity="RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0",
            resource_manager=manager,
            resource_manager_owner="DeviceMonitor initial discovery",
            io_lock=dmm_reader._dmm_lock,
        )
        candidate = MagicMock()
        candidate.resource_name = "USB::MOCK::DMM"

        updated = self.monitor.publish_run_all_dmm_session(
            candidate,
            expected_generation=current.generation,
            resource_manager=manager,
            identity="RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0",
        )

        self.assertIs(updated.handle, candidate)
        self.assertIs(updated.resource_manager, manager)
        self.assertEqual(
            updated.resource_manager_owner,
            "DeviceMonitor initial discovery",
        )

    def test_generic_dmm_retry_uses_equipment_self_test_discovery_helper(self):
        saved_resource = "USB0::0x1AB1::0x0C94::ORIGINAL::0::INSTR"
        self.handle.resource_name = saved_resource
        self.handle.close = MagicMock()
        replacement = MagicMock(resource_name=saved_resource)
        replacement.query.return_value = "RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0"
        manager = MagicMock()
        manager.list_resources.return_value = (saved_resource,)
        manager.open_resource.return_value = replacement
        self.registry.publish(
            "dmm", self.handle,
            identity="RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0",
            resource_manager=manager, io_lock=dmm_reader._dmm_lock,
        )

        def acknowledge(_title, _message, _image, _kind, _choices, callback):
            self.assertEqual(_kind, "retry_abort")
            callback(1, None)

        self.screen._queue_popup = acknowledge
        with patch.object(dmm_reader.time, "sleep"):
            self.assertTrue(dmm_reader._recover_dmm(self.screen, context="unit test"))

        manager.open_resource.assert_called_once_with(saved_resource)
        manager.list_resources.assert_called_once_with()
        manager.close.assert_not_called()
        self.handle.close.assert_called_once_with()
        self.assertIs(self.registry.get("dmm").handle, replacement)
        self.assertEqual(self.registry.get("dmm").resource_name, saved_resource)
        self.assertIs(self.registry.get("dmm").resource_manager, manager)
        self.assertIs(self.worker.dmm_connection, replacement)
        self.assertEqual(replacement.query.call_count, 3)

    def test_generic_operation_recovers_and_retries_same_read_after_repeated_failures(self):
        exact_resource = "USB0::0x1AB1::0x0C94::DM3O273902020::0::INSTR"
        manager = MagicMock()
        manager.list_resources.return_value = (exact_resource,)
        stale = MagicMock(resource_name=exact_resource)
        first = MagicMock(resource_name=exact_resource)
        second = MagicMock(resource_name=exact_resource)
        for candidate in (first, second):
            candidate.query.return_value = "RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0"
        self.registry.publish(
            "dmm", stale, resource_name=exact_resource,
            identity="RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0",
            resource_manager=manager, io_lock=dmm_reader._dmm_lock,
        )
        manager.open_resource.side_effect = [first, second]
        dmm_reader.sync_run_all_session()
        popup_calls = []

        def retry_popup(_title, _message, _image, buttons, _timer, callback):
            popup_calls.append(buttons)
            callback(1, None)

        self.screen._queue_popup = retry_popup
        attempts = []

        def interrupted_read():
            attempts.append(dmm_reader._dmm)
            if len(attempts) < 3:
                raise OSError("VI_ERROR_IO")
            return "recovered reading"

        result = dmm_reader.execute_dmm_operation(self.screen, interrupted_read)
        self.assertEqual(result, "recovered reading")
        self.assertEqual(len(attempts), 3)
        self.assertIs(attempts[0], stale)
        self.assertIs(attempts[1], first)
        self.assertIs(attempts[2], second)
        self.assertEqual(popup_calls, ["retry_abort", "retry_abort"])
        self.assertIs(self.registry.get("dmm").handle, second)
        stale.close.assert_called_once_with()
        first.close.assert_called_once_with()
        self.assertEqual(manager.open_resource.call_count, 2)
        self.assertEqual(manager.list_resources.call_count, 2)

    def test_single_and_full_test_recover_and_retry_interrupted_measurement(self):
        resource = "USB0::0x1AB1::0x0C94::DM3O273902020::0::INSTR"
        for screen_type in (SingleTestScreen, FullTestScreen):
            with self.subTest(screen=screen_type.__name__):
                dmm_reader.unbind_run_all_session()
                registry = InstrumentRegistry()
                manager = MagicMock()
                manager.list_resources.return_value = (
                    "USB0::0x0E11::0x1234::PSU::INSTR",
                    "USB0::0x0699::0x03C4::SCOPE::INSTR",
                    "ASRL3::INSTR",
                    resource,
                )
                stale = MagicMock(resource_name=resource)
                stale.write.side_effect = OSError("VI_ERROR_IO")
                replacement = MagicMock(resource_name=resource)
                replacement.query.return_value = "RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0"
                replacement.query.side_effect = [
                    "RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0",
                    "RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0",
                    "RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0",
                    "5.0",
                ]
                manager.open_resource.return_value = replacement
                recorded_results = []
                popup_calls = []
                registry.publish(
                    "dmm", stale, resource_name=resource,
                    identity="RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0",
                    resource_manager=manager, io_lock=dmm_reader._dmm_lock,
                )
                screen = SimpleNamespace(
                    instrument_registry=registry,
                    abort_event=threading.Event(),
                    log_signal=Signal(),
                    _current_device_name="DMM integration",
                    register_test_result=recorded_results.append,
                )

                def retry_popup(title, message, _image, buttons, _timer, callback):
                    self.assertEqual(title, "DMM Connection Lost")
                    self.assertEqual(buttons, "retry_abort")
                    self.assertIn("Please verify:\n- DMM power is ON.", message)
                    self.assertIn("Retry: Recover the DMM connection and repeat", message)
                    self.assertIn("Abort: Stop the test.", message)
                    popup_calls.append(buttons)
                    callback(1, None)

                screen._queue_popup = retry_popup
                screen_type._bind_dmm_session_owner(screen)
                with patch.object(dmm_reader.time, "sleep"), patch.object(
                        dmm_reader._pyvisa, "ResourceManager") as resource_manager_factory:
                    result = dmm_reader.read_voltage(
                        screen, "Integration", min_val="4V", max_val="6V",
                    )

                self.assertEqual(result["value"], 5.0)
                self.assertEqual(recorded_results, ["PASS"])
                self.assertEqual(popup_calls, ["retry_abort"])
                self.assertIs(registry.get("dmm").handle, replacement)
                self.assertTrue(registry.get("dmm").connected)
                self.assertIs(dmm_reader._dmm, replacement)
                stale.close.assert_called_once_with()
                self.assertEqual(stale.write.call_args_list, [
                    unittest.mock.call(":FUNCtion:VOLTage:DC"),
                ])
                self.assertEqual(replacement.write.call_args_list, [
                    unittest.mock.call("*CLS"),
                    unittest.mock.call(":FUNCtion:VOLTage:DC"),
                ])
                self.assertEqual(replacement.query.call_args_list[-1],
                                 unittest.mock.call(":MEASure:VOLTage:DC?"))
                manager.open_resource.assert_called_once_with(resource)
                manager.list_resources.assert_called_once_with()
                self.assertEqual(manager.open_resource.call_args_list,
                                 [unittest.mock.call(resource)])
                resource_manager_factory.assert_not_called()

    def test_single_and_full_test_abort_stops_interrupted_dmm_read(self):
        resource = "USB0::0x1AB1::0x0C94::DM3O273902020::0::INSTR"
        for screen_type in (SingleTestScreen, FullTestScreen):
            with self.subTest(screen=screen_type.__name__):
                dmm_reader.unbind_run_all_session()
                registry = InstrumentRegistry()
                manager = MagicMock()
                handle = MagicMock(resource_name=resource)
                handle.query.side_effect = OSError("VI_ERROR_IO")
                registry.publish(
                    "dmm", handle, resource_name=resource,
                    identity="RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0",
                    resource_manager=manager, io_lock=dmm_reader._dmm_lock,
                )
                abort_event = threading.Event()
                abort_signal = Signal()
                screen = SimpleNamespace(
                    instrument_registry=registry,
                    abort_event=abort_event,
                    _dmm_abort_requested_signal=abort_signal,
                    log_signal=Signal(),
                    _current_device_name="DMM abort integration",
                )
                callbacks = []

                def abort_popup(title, message, _image, buttons, _timer, callback):
                    self.assertEqual(title, "DMM Connection Lost")
                    self.assertEqual(buttons, "retry_abort")
                    self.assertIn("Retry: Recover the DMM connection and repeat", message)
                    callbacks.append(callback)
                    callback(0, None)

                screen._queue_popup = abort_popup
                screen_type._bind_dmm_session_owner(screen)
                with patch.object(dmm_reader.time, "sleep"), self.assertRaises(
                        dmm_reader.DMMOperationAborted):
                    dmm_reader.read_voltage(screen, "Abort integration")

                self.assertTrue(abort_event.is_set())
                self.assertEqual(len(callbacks), 1)
                handle.query.assert_called_once_with(":MEASure:VOLTage:DC?")
                manager.open_resource.assert_not_called()
                manager.list_resources.assert_not_called()

    def test_single_and_full_test_resume_interrupted_resistance_read(self):
        resource = "USB0::0x1AB1::0x0C94::DM3O273902020::0::INSTR"
        for screen_type in (SingleTestScreen, FullTestScreen):
            with self.subTest(screen=screen_type.__name__):
                dmm_reader.unbind_run_all_session()
                registry = InstrumentRegistry()
                manager = MagicMock()
                manager.list_resources.return_value = (resource,)
                stale = MagicMock(resource_name=resource)
                stale.query.side_effect = OSError("VI_ERROR_IO")
                replacement = MagicMock(resource_name=resource)
                replacement.query.side_effect = [
                    "RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0",
                    "RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0",
                    "RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0",
                    "100.0",
                ]
                manager.open_resource.return_value = replacement
                results = []
                screen = SimpleNamespace(
                    instrument_registry=registry,
                    abort_event=threading.Event(),
                    log_signal=Signal(),
                    _current_device_name="DMM resistance integration",
                    register_test_result=results.append,
                )
                registry.publish(
                    "dmm", stale, resource_name=resource,
                    identity="RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0",
                    resource_manager=manager, io_lock=dmm_reader._dmm_lock,
                )
                screen._queue_popup = lambda *args, **kwargs: kwargs["callback"](1, None)
                screen_type._bind_dmm_session_owner(screen)
                with patch.object(dmm_reader.time, "sleep"):
                    result = dmm_reader.read_resistance(
                        screen, "Resistance integration", min_val=90, max_val=110,
                    )

                self.assertEqual(result["value"], 100.0)
                self.assertEqual(results, ["PASS"])
                self.assertIs(registry.get("dmm").handle, replacement)
                stale.close.assert_called_once_with()
                self.assertEqual(stale.query.call_args_list, [
                    unittest.mock.call(":MEASure:RESistance?"),
                ])
                self.assertEqual(replacement.write.call_args_list, [
                    unittest.mock.call("*CLS"),
                    unittest.mock.call(":FUNCtion:RESistance"),
                ])
                self.assertEqual(replacement.query.call_args_list[-1],
                                 unittest.mock.call(":MEASure:RESistance?"))
                manager.open_resource.assert_called_once_with(resource)

    def test_initial_discovery_uses_existing_manager_and_publishes_actual_address(self):
        dmm_reader.unbind_run_all_session()
        resource = "USB0::0x1AB1::0x0C94::CURRENT-DM3068::0::INSTR"
        manager = MagicMock()
        manager.list_resources.return_value = (
            "USB0::0x1AB1::0x0E11::PSU::INSTR",
            "USB0::0x0699::0x03C4::SCOPE::INSTR",
            resource,
        )
        candidate = MagicMock(resource_name=resource)
        candidate.query.return_value = "RIGOL TECHNOLOGIES,DM3068,SERIAL-42,1.0"
        manager.open_resource.return_value = candidate
        registry = InstrumentRegistry()
        screen = SimpleNamespace(
            instrument_registry=registry, abort_event=threading.Event(),
            log_signal=Signal(), _current_device_name="DMM initial discovery",
        )
        SingleTestScreen._bind_dmm_session_owner(screen)
        with patch.object(dmm_reader._pyvisa, "ResourceManager", return_value=manager), \
                patch.object(dmm_reader, "_rm", None), patch.object(dmm_reader, "_dmm", None):
            self.assertTrue(dmm_reader.ensure_dmm_connected(screen))

        session = registry.get("dmm")
        self.assertTrue(session.connected)
        self.assertIs(session.handle, candidate)
        self.assertEqual(session.resource_name, resource)
        self.assertIs(session.resource_manager, manager)
        manager.open_resource.assert_called_once_with(resource)
        self.assertEqual(candidate.query.call_args_list, [
            unittest.mock.call("*IDN?"), unittest.mock.call("*IDN?"),
            unittest.mock.call("*IDN?"),
        ])

    def test_dmm_abort_from_single_or_full_measurement_enters_screen_abort_path(self):
        for screen_type in (SingleTestScreen, FullTestScreen):
            with self.subTest(screen=screen_type.__name__):
                event = threading.Event()
                abort_signal = MagicMock()
                screen = SimpleNamespace(
                    abort_event=event, _dmm_abort_requested_signal=abort_signal,
                    log_signal=Signal(), _queue_popup=MagicMock(),
                )
                with patch.object(
                        dmm_reader, "execute_dmm_operation",
                        side_effect=dmm_reader.DMMOperationAborted()):
                    with self.assertRaises(dmm_reader.DMMOperationAborted):
                        dmm_reader.read_voltage(screen, "Abort integration")
                self.assertTrue(event.is_set())
                abort_signal.emit.assert_called_once_with()

    def test_generic_operation_abort_does_not_reopen_or_repeat_measurement(self):
        manager = MagicMock()
        exact_resource = "USB0::0x1AB1::0x0C94::DM3O273902020::0::INSTR"
        self.registry.publish(
            "dmm", self.handle, resource_name=exact_resource,
            identity="RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0",
            resource_manager=manager, io_lock=dmm_reader._dmm_lock,
        )
        operation = MagicMock(side_effect=OSError("VI_ERROR_IO"))

        def abort_popup(_title, _message, _image, buttons, _timer, callback):
            self.assertEqual(buttons, "retry_abort")
            callback(0, None)

        self.screen._queue_popup = abort_popup
        with self.assertRaises(dmm_reader.DMMOperationAborted):
            dmm_reader.execute_dmm_operation(self.screen, operation)
        operation.assert_called_once_with()
        manager.open_resource.assert_not_called()

    def test_stale_candidate_is_closed_and_newer_session_wins(self):
        newer = MagicMock()
        newer.resource_name = "USB::MOCK::NEWER"
        candidate = MagicMock()
        candidate.resource_name = "USB::MOCK::STALE"
        rm = MagicMock()
        resource = "USB0::0x1AB1::0x0C94::MOCK::INSTR"
        rm.list_resources.return_value = (resource,)
        generation = self.registry.get("dmm").generation
        self.registry.publish("dmm", newer, identity="RIGOL,DM", expected_generation=generation,
                              resource_manager=rm)
        rm.open_resource.return_value = candidate
        candidate.query.return_value = "RIGOL TECHNOLOGIES,DM3068"
        with patch.object(dmm_reader._pyvisa, "ResourceManager", return_value=rm):
            self.assertTrue(dmm_reader._selftest_discover_rigol_usb(
                self.screen, expected_generation=generation,
            ))
        self.assertIs(self.registry.get("dmm").handle, newer)
        self.assertIs(self.worker.dmm_connection, newer)
        candidate.close.assert_called_once_with()

    def test_stale_failed_transaction_cannot_close_newer_session(self):
        failed = self.registry.get("dmm")
        newer = MagicMock()
        newer.resource_name = "USB0::MOCK::NEWER"
        self.registry.publish("dmm", newer, identity="RIGOL,DM")
        self.assertFalse(dmm_reader._close_dmm_handle(
            expected_handle=failed.handle, expected_generation=failed.generation,
        ))
        failed.handle.close.assert_not_called()
        newer.close.assert_not_called()
        self.assertIs(self.registry.get("dmm").handle, newer)

    def test_candidate_failure_closes_only_candidate_and_keeps_shared_rm(self):
        rm = MagicMock()
        self.handle.resource_name = "USB0::0x1AB1::0x0C94::DM3O273902020::0::INSTR"
        candidate = MagicMock()
        candidate.query.side_effect = RuntimeError("VI_ERROR_IO")
        rm.list_resources.return_value = (
            "USB0::0x1AB1::0x0C94::DM3O273902020::0::INSTR",
        )
        rm.open_resource.return_value = candidate
        self.registry.publish("dmm", self.handle, identity="RIGOL,DM",
                              resource_manager=rm, io_lock=dmm_reader._dmm_lock)
        dmm_reader._close_dmm_handle()
        with patch.object(dmm_reader._pyvisa, "ResourceManager") as new_manager:
            self.assertFalse(dmm_reader._selftest_discover_rigol_usb(
                self.screen,
                expected_generation=self.registry.get("dmm").generation,
            ))
        new_manager.assert_not_called()
        candidate.close.assert_called_once_with()
        rm.list_resources.assert_called_once_with()
        rm.close.assert_not_called()
        current = self.registry.get("dmm")
        self.assertFalse(current.connected)
        self.assertIsNone(current.handle)
        self.assertIs(current.resource_manager, rm)

    def test_candidate_validation_rejects_another_dm_serial(self):
        rm = MagicMock()
        self.handle.resource_name = "USB0::0x1AB1::0x0C94::DM3O273902020::0::INSTR"
        candidate = MagicMock()
        candidate.query.return_value = "RIGOL TECHNOLOGIES,DM3068,OTHER-SERIAL,1.0"
        rm.list_resources.return_value = (
            "USB0::0x1AB1::0x0C94::DM3O273902020::0::INSTR",
        )
        rm.open_resource.return_value = candidate
        self.registry.publish(
            "dmm", self.handle,
            identity="RIGOL TECHNOLOGIES,DM3068,DM3O273902020,1.0",
            resource_manager=rm,
        )
        dmm_reader._close_dmm_handle()
        generation = self.registry.get("dmm").generation
        self.assertFalse(dmm_reader._selftest_discover_rigol_usb(
            self.screen, expected_generation=generation,
        ))
        candidate.close.assert_called_once_with()
        rm.list_resources.assert_called_once_with()
        self.assertFalse(self.registry.get("dmm").connected)

    def test_abort_during_candidate_validation_closes_candidate_without_publish(self):
        rm = MagicMock()
        candidate = MagicMock()
        candidate.query.side_effect = lambda _cmd: (
            self.screen.abort_event.set() or "RIGOL,DM3068"
        )
        rm.list_resources.return_value = (
            "USB0::0x1AB1::0x0C94::MOCK::0::INSTR",
        )
        rm.open_resource.return_value = candidate
        self.registry.publish("dmm", self.handle, identity="RIGOL,DM",
                              resource_manager=rm)
        dmm_reader._close_dmm_handle()
        generation = self.registry.get("dmm").generation
        with patch.object(dmm_reader._pyvisa, "ResourceManager", return_value=rm):
            self.assertFalse(dmm_reader._selftest_discover_rigol_usb(
                self.screen, expected_generation=generation,
            ))
        candidate.close.assert_called_once_with()
        self.assertFalse(self.registry.get("dmm").connected)
        self.assertIsNone(self.worker.dmm_connection)
        self.screen.abort_event.clear()

    def test_failed_recovery_clears_closed_session_as_disconnected(self):
        old = self.registry.get("dmm")
        dmm_reader._close_dmm_handle()
        session = self.registry.get("dmm")
        self.handle.close.assert_called_once_with()
        self.assertFalse(session.connected)
        self.assertIsNone(session.handle)
        self.assertIsNone(self.worker.dmm_connection)
        self.assertGreater(session.generation, old.generation)

    def test_only_one_recovery_owner_waits_for_existing_sequence(self):
        dmm_reader._dmm_reconnect_lock.acquire()
        dmm_reader._dmm_ready_event.clear()
        outcome = []
        self.screen.abort_event.set()
        try:
            thread = threading.Thread(
                target=lambda: outcome.append(dmm_reader._selftest_discover_rigol_usb(self.screen))
            )
            thread.start()
            thread.join(1)
            self.assertFalse(thread.is_alive())
            self.assertEqual(outcome, [False])
        finally:
            self.screen.abort_event.clear()
            dmm_reader._dmm_ready_event.set()
            dmm_reader._dmm_reconnect_lock.release()

    def test_failed_listener_stop_defers_replacement(self):
        old = MagicMock()
        old.device_type = DeviceType.DMM
        old.resource = self.handle
        old.isRunning.return_value = True
        old._running = False
        old.stop = MagicMock()
        old.wait = MagicMock()
        self.monitor._listeners = [old]
        with patch.object(self.monitor, "_new_dmm_listener") as factory:
            self.assertFalse(self.monitor._ensure_dmm_listener(MagicMock()))
        self.assertEqual(self.monitor._listeners, [old])
        self.assertIsNotNone(self.monitor._pending_dmm_listener_handle)
        factory.assert_not_called()

    def test_timer_stops_and_restarts_via_owner_thread(self):
        self.monitor._reconnect_timer.start(60000)
        result = []

        def control(method):
            result.append(method())

        thread = threading.Thread(target=control, args=(self.monitor.pause_for_self_test,))
        thread.start()
        deadline = time.monotonic() + 2
        while thread.is_alive() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        thread.join(0.1)
        self.assertEqual(result, [True])
        self.assertFalse(self.monitor._reconnect_timer.isActive())

        thread = threading.Thread(target=self.monitor.resume_after_self_test)
        thread.start()
        deadline = time.monotonic() + 2
        while thread.is_alive() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        thread.join(0.1)
        self.assertTrue(self.monitor._reconnect_timer.isActive())

    def test_failed_listener_quiesce_rolls_monitoring_back(self):
        listener = MagicMock()
        listener.device_type = DeviceType.DMM
        listener.resource = self.handle
        listener._running = True
        listener.isRunning.return_value = True
        listener.pause.return_value = False
        self.monitor._listeners = [listener]
        self.monitor._reconnect_timer.start(60000)
        self.assertFalse(self.monitor.pause_for_self_test(threading.Event()))
        listener.resume.assert_called_once_with()
        self.assertTrue(self.monitor._reconnect_timer.isActive())
        self.assertFalse(self.monitor._self_test_status_suppressed)

    def test_abort_during_dmm_lock_wait_never_reports_pass(self):
        dmm_reader._dmm_lock.acquire()
        try:
            result = []
            thread = threading.Thread(
                target=lambda: result.append(
                    dmm_reader.read_voltage_for_self_test(self.screen)
                )
            )
            thread.start()
            time.sleep(0.1)
            self.screen.abort_event.set()
            thread.join(1)
            self.assertFalse(thread.is_alive())
            self.assertEqual(result[0]["result"], "FAIL")
            self.assertNotIn("PASS", [args[0] for args in self.screen.log_signal.items])
        finally:
            dmm_reader._dmm_lock.release()

    def test_abort_after_measurement_does_not_return_a_pass_value(self):
        def aborting_operation():
            self.screen.abort_event.set()
            return "12.0"

        with patch.object(dmm_reader, "_raw_voltage_query", aborting_operation):
            result = dmm_reader.read_voltage_for_self_test(self.screen)
        self.assertEqual(result["result"], "FAIL")


if __name__ == "__main__":
    unittest.main()
