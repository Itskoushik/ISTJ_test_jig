"""Hardware-free tests for Equipment Self Test's Run All orchestration."""

import unittest
from threading import Event
from types import SimpleNamespace
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch
from PyQt5.QtCore import QCoreApplication

from screens.equipment_self_check_screen import SelfTestWorker
from devices.device_monitor import DeviceMonitor
from devices.device_types import DeviceType
from devices.instrument_registry import InstrumentRegistry


DEPENDENT = "Microcontroller"
SECOND_DEPENDENT = "DMM (Digital Multimeter)"
NON_DEPENDENT = "Ethernet"


def make_worker(devices, *, all_devices=True):
    worker = SelfTestWorker(
        "All Devices" if all_devices else devices[0],
        all_devices,
        list(devices),
        [],
        monitor=None,
    )
    worker._pre_step_ch3_and_sync = Mock(return_value=True)
    worker._run_single = Mock()
    worker._force_psu_ch1_ch2_off = Mock(return_value=True)
    worker.check_abort = Mock()
    worker.abortable_sleep = Mock()
    return worker


class _MockListener:
    def __init__(self, device_type, handle, *, stops):
        self.device_type = device_type
        self.psu_inst = handle
        self._running = True
        self.running = True
        self.stops = stops

    def stop(self):
        self._running = False
        if self.stops:
            self.running = False

    def wait(self, _timeout):
        pass

    def isRunning(self):
        return self.running


class SelfTestPrestepOrchestrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def test_device_monitor_rebinds_psu_consumers_on_session_replacement(self):
        monitor = DeviceMonitor()
        monitor.registry = InstrumentRegistry()
        old_handle = MagicMock()
        replacement = MagicMock()
        replacement.resource_name = "USB::MOCK::PSU-NEW"
        monitor._worker = SimpleNamespace(
            psu_inst=old_handle, device_status={"PSU (Power Supply)": False},
        )
        psu_listener = SimpleNamespace(
            device_type=DeviceType.PSU, psu_inst=old_handle, psu_lock=None,
        )
        mcu_listener = SimpleNamespace(
            device_type=DeviceType.MCU, psu_inst=old_handle, psu_lock=None,
        )
        monitor._listeners = [psu_listener, mcu_listener]
        rm = MagicMock()

        monitor.publish_psu_session(replacement, rm, "DeviceMonitor")

        self.assertIs(monitor.registry.get("psu").handle, replacement)
        self.assertIs(monitor.registry.get("psu").resource_manager, rm)
        self.assertIs(monitor._worker.psu_inst, replacement)
        self.assertTrue(monitor._worker.device_status["PSU (Power Supply)"])
        for listener in monitor._listeners:
            self.assertIs(listener.psu_inst, replacement)
            self.assertIs(listener.psu_lock, monitor._psu_lock)

    def test_monitor_reconnect_tries_registered_psu_resource_before_scan(self):
        monitor = DeviceMonitor()
        manager = MagicMock()
        old = MagicMock()
        old.resource_name = "USB0::0x1AB1::0x0E11::KNOWN::INSTR"
        monitor.registry.publish("psu", old, resource_manager=manager,
                                 resource_manager_owner="ConnectionWorker",
                                 io_lock=monitor._psu_lock)
        monitor.registry.mark_disconnected("psu", "test reconnect", clear_handle=True)
        monitor._worker = SimpleNamespace(
            psu_inst=None, device_status={"PSU (Power Supply)": False},
            resource_managers={}, psu_lock=monitor._psu_lock,
        )
        candidate = MagicMock()
        candidate.resource_name = old.resource_name
        candidate.query.return_value = "RIGOL TECHNOLOGIES,DP832,MOCK,1.0"
        manager.open_resource.return_value = candidate
        monitor._start = Mock(side_effect=lambda listener: monitor._listeners.append(listener))

        with patch("time.sleep"), patch(
                "devices.device_monitor.PSUListener",
                side_effect=lambda handle, _lock, **_kwargs: _MockListener(
                    DeviceType.PSU, handle, stops=False,
                )):
            self.assertTrue(monitor._try_reconnect_psu())

        manager.open_resource.assert_called_once_with(old.resource_name, timeout=3000)
        manager.list_resources.assert_not_called()
        self.assertIs(monitor.registry.get("psu").handle, candidate)
        self.assertIs(monitor._worker.psu_inst, candidate)
        self.assertEqual(len(monitor._listeners), 1)
        self.assertTrue(monitor._listeners[0].isRunning())

    def test_idle_psu_reconnect_restores_ch3_only_when_istj_also_went_down(self):
        for istj_disconnected in (False, True):
            with self.subTest(istj_disconnected=istj_disconnected):
                monitor = DeviceMonitor()
                manager = MagicMock()
                old = MagicMock()
                old.resource_name = "USB::MOCK::PSU"
                monitor.registry.publish("psu", old, resource_manager=manager,
                                         io_lock=monitor._psu_lock)
                monitor.registry.mark_disconnected("psu", "USB removed", clear_handle=True)
                monitor._worker = SimpleNamespace(
                    psu_inst=None,
                    device_status={"PSU (Power Supply)": False},
                    resource_managers={},
                )
                monitor._disconnected_devices = {"PSU (Power Supply)"}
                if istj_disconnected:
                    monitor._disconnected_devices.add("Microcontroller")
                candidate = MagicMock()
                candidate.resource_name = old.resource_name
                candidate.query.side_effect = [
                    "RIGOL TECHNOLOGIES,DP832,MOCK,1.0",
                    "OFF",
                    "ON",
                ]
                manager.open_resource.return_value = candidate
                monitor._ensure_psu_listener = MagicMock(return_value=True)

                with patch("time.sleep"):
                    self.assertTrue(monitor._try_reconnect_psu())

                if istj_disconnected:
                    self.assertEqual(
                        [call.args[0] for call in candidate.write.call_args_list],
                        ["SOUR3:VOLT 5.0", "SOUR3:CURR 1.0", ":OUTP CH3,ON"],
                    )
                    self.assertEqual(
                        [call.args[0] for call in candidate.query.call_args_list],
                        ["*IDN?", ":OUTP? CH3", ":OUTP? CH3"],
                    )
                else:
                    candidate.write.assert_not_called()
                    candidate.query.assert_called_once_with("*IDN?")

    def test_monitor_psu_recovery_replaces_listener_after_successful_stop(self):
        monitor = DeviceMonitor()
        manager = MagicMock()
        old = MagicMock()
        old.resource_name = "USB::MOCK::PSU"
        monitor.registry.publish("psu", old, resource_manager=manager,
                                 io_lock=monitor._psu_lock)
        monitor.registry.mark_disconnected("psu", "test reconnect", clear_handle=True)
        monitor._worker = SimpleNamespace(
            psu_inst=None, device_status={"PSU (Power Supply)": False},
            psu_lock=monitor._psu_lock,
        )
        old_listener = _MockListener(DeviceType.PSU, old, stops=True)
        monitor._listeners = [old_listener]
        candidate = MagicMock()
        candidate.resource_name = old.resource_name
        candidate.query.return_value = "RIGOL TECHNOLOGIES,DP832,MOCK,1.0"
        manager.open_resource.return_value = candidate
        started = []
        monitor._start = Mock(side_effect=lambda listener: started.append(listener) or True)

        with patch("time.sleep"), patch(
                "devices.device_monitor.PSUListener",
                side_effect=lambda handle, _lock, **_kwargs: _MockListener(
                    DeviceType.PSU, handle, stops=False,
                )):
            self.assertTrue(monitor._try_reconnect_psu())

        self.assertFalse(old_listener.isRunning())
        self.assertEqual(len(started), 1)
        self.assertIs(started[0].psu_inst, candidate)
        self.assertEqual(sum(lst.isRunning() for lst in started), 1)

    def test_running_psu_listener_defers_candidate_open_until_retry(self):
        monitor = DeviceMonitor()
        manager = MagicMock()
        old = MagicMock()
        old.resource_name = "USB::MOCK::PSU"
        monitor.registry.publish("psu", old, resource_manager=manager,
                                 io_lock=monitor._psu_lock)
        monitor.registry.mark_disconnected("psu", "test reconnect", clear_handle=True)
        monitor._worker = SimpleNamespace(
            psu_inst=None, device_status={"PSU (Power Supply)": False},
            psu_lock=monitor._psu_lock,
        )
        old_listener = _MockListener(DeviceType.PSU, old, stops=False)
        monitor._listeners = [old_listener]
        monitor._start = Mock(side_effect=lambda listener: monitor._listeners.append(listener))

        with patch("time.sleep"):
            self.assertFalse(monitor._try_reconnect_psu())
        manager.open_resource.assert_not_called()
        self.assertEqual(monitor.registry.get("psu").handle, None)
        self.assertEqual(len(monitor._listeners), 1)

        old_listener.running = False
        candidate = MagicMock()
        candidate.resource_name = old.resource_name
        candidate.query.return_value = "RIGOL TECHNOLOGIES,DP832,MOCK,1.0"
        manager.open_resource.return_value = candidate
        with patch("time.sleep"), patch(
                "devices.device_monitor.PSUListener",
                side_effect=lambda handle, _lock, **_kwargs: _MockListener(
                    DeviceType.PSU, handle, stops=False,
                )):
            self.assertTrue(monitor._try_reconnect_psu())

        manager.open_resource.assert_called_once_with(old.resource_name, timeout=3000)
        self.assertIs(monitor.registry.get("psu").handle, candidate)
        active = [lst for lst in monitor._listeners if lst.isRunning()]
        self.assertEqual(len(active), 1)
        self.assertIs(active[0].psu_inst, candidate)

    def test_stale_psu_candidate_is_closed_and_winner_remains_bound(self):
        monitor = DeviceMonitor()
        manager = MagicMock()
        old = MagicMock()
        old.resource_name = "USB::MOCK::PSU"
        monitor.registry.publish("psu", old, resource_manager=manager,
                                 io_lock=monitor._psu_lock)
        monitor.registry.mark_disconnected("psu", "test reconnect", clear_handle=True)
        monitor._worker = SimpleNamespace(
            psu_inst=None, device_status={"PSU (Power Supply)": False},
            resource_managers={}, psu_lock=monitor._psu_lock,
        )
        winner = MagicMock()
        winner.resource_name = "USB::MOCK::PSU-WINNER"
        candidate = MagicMock()
        candidate.resource_name = old.resource_name
        candidate.query.return_value = "RIGOL TECHNOLOGIES,DP832,MOCK,1.0"

        def publish_winner(_command):
            monitor.registry.publish(
                "psu", winner,
                resource_name=winner.resource_name,
                identity="RIGOL TECHNOLOGIES,DP832,WINNER,1.0",
                resource_manager=manager,
                resource_manager_owner="concurrent owner",
                io_lock=monitor._psu_lock,
            )
            return "RIGOL TECHNOLOGIES,DP832,MOCK,1.0"

        candidate.query.side_effect = publish_winner
        manager.open_resource.return_value = candidate
        monitor._listeners = []
        monitor._start = Mock(side_effect=lambda listener: monitor._listeners.append(listener) or True)

        with patch("time.sleep"), patch(
                "devices.device_monitor.PSUListener",
                side_effect=lambda handle, _lock, **_kwargs: _MockListener(
                    DeviceType.PSU, handle, stops=False,
                )):
            self.assertTrue(monitor._try_reconnect_psu())

        self.assertIs(monitor.registry.get("psu").handle, winner)
        self.assertIs(monitor._worker.psu_inst, winner)
        self.assertTrue(monitor._worker.device_status["PSU (Power Supply)"])
        candidate.close.assert_called_once_with()
        active = [lst for lst in monitor._listeners
                  if lst.device_type == DeviceType.PSU and lst.isRunning()]
        self.assertEqual(len(active), 1)
        self.assertIs(active[0].psu_inst, winner)

    def test_psu_publication_rejects_stale_generation_without_overwriting_winner(self):
        monitor = DeviceMonitor()
        manager = MagicMock()
        monitor.registry.publish("psu", MagicMock(), resource_manager=manager,
                                 resource_manager_owner="shared", io_lock=monitor._psu_lock)
        generation = monitor.registry.get("psu").generation
        winner = MagicMock()
        winner.resource_name = "USB::MOCK::WINNER"
        monitor.publish_psu_session(winner, manager, "winner")
        stale = MagicMock()
        stale.resource_name = "USB::MOCK::STALE"

        result = monitor.publish_psu_session(
            stale, manager, "stale", expected_generation=generation,
        )

        self.assertIsNone(result)
        self.assertIs(monitor.registry.get("psu").handle, winner)
        self.assertIsNot(monitor.registry.get("psu").handle, stale)

    def test_monitor_dmm_recovery_uses_only_registered_resource(self):
        monitor = DeviceMonitor()
        manager = MagicMock()
        old = MagicMock()
        old.resource_name = "USB0::0x1AB1::0x0C94::KNOWN-DMM::INSTR"
        monitor.registry.publish(
            "dmm", old, identity="RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0",
            resource_manager=manager,
        )
        monitor.registry.mark_disconnected("dmm", "test reconnect", clear_handle=True)
        monitor._worker = SimpleNamespace(
            dmm_connection=None,
            device_status={"DMM (Digital Multimeter)": False},
        )
        candidate = MagicMock()
        candidate.query.return_value = "RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0"
        manager.open_resource.return_value = candidate
        monitor._start = Mock(side_effect=lambda listener: monitor._listeners.append(listener))

        with patch("time.sleep"):
            self.assertTrue(monitor._try_reconnect_dmm())

        manager.open_resource.assert_called_once_with(old.resource_name, timeout=3000)
        manager.list_resources.assert_not_called()
        self.assertIs(monitor.registry.get("dmm").handle, candidate)
        self.assertIs(monitor._worker.dmm_connection, candidate)
        self.assertEqual(candidate.mock_calls[:1], [
            unittest.mock.call.query("*IDN?"),
        ])

    def test_monitor_dmm_identity_failure_closes_candidate_without_publishing(self):
        monitor = DeviceMonitor()
        manager = MagicMock()
        old = MagicMock()
        old.resource_name = "USB0::0x1AB1::0x0C94::KNOWN-DMM::INSTR"
        monitor.registry.publish(
            "dmm", old,
            identity="RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0",
            resource_manager=manager,
        )
        monitor.registry.mark_disconnected("dmm", "test reconnect", clear_handle=True)
        monitor._worker = SimpleNamespace(
            dmm_connection=None,
            device_status={"DMM (Digital Multimeter)": False},
        )
        candidate = MagicMock()
        candidate.query.side_effect = OSError("VI_ERROR_IO during *IDN?")
        manager.open_resource.return_value = candidate

        with patch("time.sleep"):
            self.assertFalse(monitor._try_reconnect_dmm())

        candidate.write.assert_not_called()
        candidate.close.assert_called_once_with()
        self.assertFalse(monitor.registry.get("dmm").connected)
        self.assertIsNone(monitor.registry.get("dmm").handle)
        self.assertIsNone(monitor._worker.dmm_connection)

    def test_handles_alive_dmm_validation_does_not_clear_status(self):
        monitor = DeviceMonitor()
        dmm = MagicMock()
        dmm.query.return_value = "RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0"
        psu = MagicMock()
        psu.query.return_value = "RIGOL DP832"
        scope = MagicMock()
        scope.query.return_value = "TEKTRONIX TBS"
        worker = SimpleNamespace(
            psu_inst=psu, dmm_connection=dmm, oscilloscope_connection=scope,
        )
        monitor.registry.publish("dmm", dmm)

        self.assertTrue(monitor.handles_alive(worker))

        dmm.write.assert_not_called()
        dmm.query.assert_called_once_with("*IDN?")
        dmm.close.assert_not_called()

    def test_recovered_psu_handle_is_published_to_registry_and_monitor_worker(self):
        registry = InstrumentRegistry()
        manager = MagicMock()
        registry.publish(
            "psu", MagicMock(), resource_manager=manager,
            resource_manager_owner="DeviceMonitor",
        )
        monitor_worker = SimpleNamespace()
        monitor = SimpleNamespace(
            registry=registry, _worker=monitor_worker,
            _psu_lock=object(),
        )
        worker = SelfTestWorker("All Devices", True, [], [], monitor=monitor)
        replacement = MagicMock()
        replacement.resource_name = "USB::MOCK::PSU-NEW"
        worker.psu.psu_inst = replacement
        worker.psu.psu_lock = monitor._psu_lock

        with patch("core.dmm_reader.sync_run_all_session", return_value=None), \
                patch("devices.apx_analyzer.get_apx", return_value=None):
            worker._sync_registry_sessions()

        session = registry.get("psu")
        self.assertIs(session.handle, replacement)
        self.assertTrue(session.connected)
        self.assertIs(session.resource_manager, manager)
        self.assertIs(session.io_lock, monitor._psu_lock)
        self.assertIs(monitor_worker.psu_inst, replacement)

    def test_run_all_executes_shared_pre_step_once_before_multiple_tests(self):
        worker = make_worker([DEPENDENT, SECOND_DEPENDENT])
        events = []
        worker._pre_step_ch3_and_sync.side_effect = lambda name: events.append(("pre", name)) or True
        worker._run_single = SelfTestWorker._run_single.__get__(worker, SelfTestWorker)
        worker._operator_event = Event()
        worker._sync_registry_sessions = Mock()
        worker._SELF_TEST_MAP = {
            DEPENDENT: lambda _worker: events.append(("test", DEPENDENT)),
            SECOND_DEPENDENT: lambda _worker: events.append(("test", SECOND_DEPENDENT)),
        }

        self.assertTrue(worker._run_all_device_tests())

        worker._pre_step_ch3_and_sync.assert_called_once_with(DEPENDENT)
        self.assertEqual(worker._force_psu_ch1_ch2_off.call_count, 2)
        self.assertEqual(events, [
            ("pre", DEPENDENT),
            ("test", DEPENDENT),
            ("test", SECOND_DEPENDENT),
        ])

    def test_failed_pre_step_skips_all_dependent_device_tests(self):
        worker = make_worker([DEPENDENT, SECOND_DEPENDENT, NON_DEPENDENT])
        worker._pre_step_ch3_and_sync.return_value = False

        self.assertFalse(worker._run_all_device_tests())

        worker._pre_step_ch3_and_sync.assert_called_once()
        worker._run_single.assert_called_once_with(
            NON_DEPENDENT,
            manage_listeners=False,
            shared_pre_step_done=False,
        )
        worker._force_psu_ch1_ch2_off.assert_called_once_with()
        self.assertFalse(worker._passed)

    def test_aborted_pre_step_propagates_and_skips_device_tests(self):
        worker = make_worker([DEPENDENT, SECOND_DEPENDENT])
        from core.test_abort import TestAbortRequested
        worker._pre_step_ch3_and_sync.side_effect = TestAbortRequested

        with self.assertRaises(TestAbortRequested):
            worker._run_all_device_tests()

        worker._run_single.assert_not_called()
        worker._force_psu_ch1_ch2_off.assert_not_called()

    def test_each_new_run_invocation_gets_its_own_pre_step(self):
        workers = [make_worker([DEPENDENT, SECOND_DEPENDENT]) for _ in range(2)]

        for worker in workers:
            self.assertTrue(worker._run_all_device_tests())

        for worker in workers:
            worker._pre_step_ch3_and_sync.assert_called_once_with(DEPENDENT)

    def test_failed_safety_shutdown_stops_later_device_tests(self):
        worker = make_worker([DEPENDENT, SECOND_DEPENDENT])
        worker._force_psu_ch1_ch2_off.side_effect = [False]

        self.assertFalse(worker._run_all_device_tests())

        worker._run_single.assert_called_once_with(
            DEPENDENT,
            manage_listeners=False,
            shared_pre_step_done=True,
        )
        self.assertFalse(worker._passed)

    def test_run_all_with_no_dependent_devices_skips_shared_pre_step(self):
        worker = make_worker([NON_DEPENDENT], all_devices=True)

        self.assertTrue(worker._run_all_device_tests())

        worker._pre_step_ch3_and_sync.assert_not_called()
        worker._run_single.assert_called_once_with(
            NON_DEPENDENT,
            manage_listeners=False,
            shared_pre_step_done=False,
        )

    def test_standalone_dependent_test_keeps_its_pre_step(self):
        worker = make_worker([DEPENDENT], all_devices=False)
        worker._run_single = SelfTestWorker._run_single.__get__(worker)
        worker._operator_event = Mock()
        worker._operator_event.clear = Mock()
        worker.check_abort = Mock()
        worker.abortable_sleep = Mock()
        worker._SELF_TEST_MAP = {DEPENDENT: lambda _worker: None}

        with patch.object(worker, "_pre_step_ch3_and_sync") as pre_step:
            worker._run_single(DEPENDENT)

        pre_step.assert_called_once_with(DEPENDENT)
        worker.abortable_sleep.assert_called_once_with(2)

    def test_standalone_dependent_test_is_skipped_when_pre_step_fails(self):
        worker = make_worker([DEPENDENT], all_devices=False)
        worker._run_single = SelfTestWorker._run_single.__get__(worker, SelfTestWorker)
        worker._operator_event = Mock()
        worker._operator_event.clear = Mock()
        worker._SELF_TEST_MAP = {DEPENDENT: Mock()}

        with patch.object(worker, "_pre_step_ch3_and_sync", return_value=False) as pre_step:
            worker._run_single(DEPENDENT)

        pre_step.assert_called_once_with(DEPENDENT)
        worker._SELF_TEST_MAP[DEPENDENT].assert_not_called()
        self.assertFalse(worker._passed)

    def test_ch3_power_on_failure_is_not_hidden_by_successful_istj_sync(self):
        worker = SelfTestWorker("All Devices", True, [DEPENDENT], [], monitor=None)
        worker.psu.psu_inst = MagicMock()
        worker.psu.find_psu = Mock(return_value=worker.psu.psu_inst)
        def psu_command(command, _retries=3):
            if "?" in command:
                return worker.psu.psu_inst.query(command)
            return ""
        worker.psu.psu_inst.query.return_value = "OFF"
        worker.psu.psu_send_command = Mock(side_effect=psu_command)
        worker.psu.ensure_channel_off = Mock(return_value=True)
        worker.psu.worker_ch3_5v = Mock(side_effect=RuntimeError("mock PSU write failure"))
        worker.abortable_sleep = Mock()
        worker._wait_for_istj_com = Mock()
        worker._prestep_log = Mock()

        import serial.tools.list_ports
        ports = [SimpleNamespace(
            device="COM_MOCK", description="ISTJ USB Serial", vid=0x0483,
        )]
        with patch.object(serial.tools.list_ports, "comports", return_value=ports), \
                patch("pyvisa.ResourceManager", return_value=MagicMock()), \
                patch("screens.equipment_self_check_screen.STM32RelayController.prepare_and_sync",
                      return_value={"status": "SYNC_CONFIRMED", "error": ""}) as sync, \
                patch("screens.equipment_self_check_screen._time.sleep"):
            result = worker._pre_step_ch3_and_sync(DEPENDENT)

        self.assertFalse(result)
        sync.assert_called_once()
        self.assertNotIn("resync_on_empty", sync.call_args.kwargs)
        worker.psu.worker_ch3_5v.assert_called_once_with()
        self.assertEqual(worker.psu.ensure_channel_off.call_args_list, [call(1), call(2)])

    def test_pre_step_leaves_an_already_on_ch3_output_untouched(self):
        worker = SelfTestWorker("All Devices", True, [DEPENDENT], [], monitor=None)
        worker.psu.psu_inst = MagicMock()
        worker.psu.find_psu = Mock(return_value=worker.psu.psu_inst)
        worker.psu.psu_inst.query.return_value = "ON"
        def psu_command(command, _retries=3):
            if "?" in command:
                return worker.psu.psu_inst.query(command)
            return ""
        worker.psu.psu_send_command = Mock(side_effect=psu_command)
        worker.psu.ensure_channel_off = Mock(return_value=True)
        worker.psu.worker_ch3_5v = Mock()
        worker.abortable_sleep = Mock()
        worker._prestep_log = Mock()

        import serial.tools.list_ports
        ports = [SimpleNamespace(
            device="COM_MOCK", description="ISTJ USB Serial", vid=0x0483,
        )]
        with patch.object(serial.tools.list_ports, "comports", return_value=ports), \
                patch("pyvisa.ResourceManager", return_value=MagicMock()), \
                patch("screens.equipment_self_check_screen.STM32RelayController.prepare_and_sync",
                      return_value={"status": "SYNC_CONFIRMED", "error": ""}) as sync, \
                patch("screens.equipment_self_check_screen._time.sleep"):
            result = worker._pre_step_ch3_and_sync(DEPENDENT)

        self.assertTrue(result)
        self.assertNotIn("resync_on_empty", sync.call_args.kwargs)
        worker.psu.worker_ch3_5v.assert_not_called()
        commands = [call.args[0] for call in worker.psu.psu_send_command.call_args_list]
        self.assertNotIn("OUTP CH3,OFF", commands)


if __name__ == "__main__":
    unittest.main()
