"""Deterministic coverage for Equipment Self Check presence notifications."""

import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from devices.device_monitor import DeviceMonitor
from devices.instrument_registry import InstrumentRegistry
from devices.windows_device_notifications import (
    WindowsUsbDeviceNotifications, _configure_device_notification_apis,
    classify_usb_device_path,
)


class EquipmentDevicePresenceLatencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _monitor_with_dmm(self):
        registry = InstrumentRegistry()
        handle = MagicMock()
        handle.resource_name = "USB0::RIGOL::DM3068::INSTR"
        registry.publish("dmm", handle, resource_name=handle.resource_name,
                         identity="RIGOL,DM3068,MOCK,1", resource_manager=MagicMock())
        monitor = DeviceMonitor()
        monitor.registry = registry
        monitor._monitoring_active = True
        monitor._worker = SimpleNamespace(
            dmm_connection=handle,
            device_status={"DMM (Digital Multimeter)": True},
        )
        self.addCleanup(lambda: monitor._reconnect_timer.stop())
        return monitor, handle

    def test_windows_path_classifies_supported_usb_instances_and_ignores_unknown_ids(self):
        self.assertEqual(
            classify_usb_device_path(r"\\?\USB#VID_1AB1&PID_0C94#A&0&1"), "DMM"
        )
        self.assertEqual(
            classify_usb_device_path(r"\\?\USB#VID_0699&PID_03C4#A&0&1"), "OSC"
        )
        self.assertEqual(
            classify_usb_device_path(r"\\?\USB#VID_9999&PID_0001#A&0&1"), "UNKNOWN"
        )

    def test_confirmed_removal_invalidates_session_and_emits_only_one_transition(self):
        monitor, handle = self._monitor_with_dmm()
        disconnected = []
        monitor.device_disconnected.connect(lambda name, reason: disconnected.append((name, reason)))
        event_time = time.perf_counter()

        monitor.handle_usb_device_change("removed", "DMM", "USB#VID_1AB1&PID_0C94", event_time)
        monitor.handle_usb_device_change("removed", "DMM", "USB#VID_1AB1&PID_0C94", event_time)

        self.assertFalse(monitor.registry.get("dmm").connected)
        self.assertIs(monitor.registry.get("dmm").handle, handle)
        self.assertIsNone(monitor._worker.dmm_connection)
        self.assertFalse(monitor._worker.device_status["DMM (Digital Multimeter)"])
        self.assertEqual(len(disconnected), 1)
        self.assertEqual(disconnected[0][0], "DMM (Digital Multimeter)")
        for thread in tuple(monitor._removal_jobs.values()):
            self.assertTrue(thread.wait(2000))

    def test_stale_oscilloscope_listener_cannot_invalidate_replacement_session(self):
        from devices.device_types import DeviceType

        registry = InstrumentRegistry()
        stale = object()
        replacement = object()
        current = registry.publish(
            "oscilloscope", replacement, resource_name="USB::scope",
            identity="TEKTRONIX,TBS1072C,123,1.0",
        )
        monitor = SimpleNamespace(
            _shutdown_in_progress=False,
            _shutdown_pending=False,
            DEVICE_UI_NAMES=DeviceMonitor.DEVICE_UI_NAMES,
            sender=lambda: SimpleNamespace(resource=stale),
            registry=registry,
            _disconnected_devices=set(),
            _worker=None,
            _self_test_status_suppressed=False,
            device_disconnected=MagicMock(),
            _schedule_device_removal_cleanup=MagicMock(),
        )

        DeviceMonitor._on_disconnected(
            monitor, DeviceType.OSC, "late failure from old listener",
        )

        after = registry.get("oscilloscope")
        self.assertIs(after.handle, replacement)
        self.assertEqual(after.generation, current.generation)
        self.assertTrue(after.connected)
        monitor._schedule_device_removal_cleanup.assert_not_called()

    def test_pnp_events_are_deferred_during_equipment_self_test(self):
        monitor, handle = self._monitor_with_dmm()
        monitor._self_test_status_suppressed = True
        monitor.handle_usb_device_change(
            "removed", "DMM", "USB#VID_1AB1&PID_0C94", time.perf_counter()
        )
        self.assertTrue(monitor.registry.get("dmm").connected)
        self.assertIs(monitor._worker.dmm_connection, handle)
        self.assertEqual(len(monitor._deferred_pnp_events), 1)

    def test_poll_dispatches_recovery_off_gui_thread_and_deduplicates_workers(self):
        monitor, _handle = self._monitor_with_dmm()
        monitor._disconnected_devices.add("DMM (Digital Multimeter)")
        entered = threading.Event()
        release = threading.Event()
        worker_threads = []

        def slow_mocked_validation():
            worker_threads.append(threading.get_ident())
            entered.set()
            release.wait(2)
            return False

        monitor._try_reconnect_dmm = slow_mocked_validation
        gui_thread = threading.get_ident()
        monitor._poll_reconnect()
        self.assertTrue(entered.wait(2), "background recovery worker did not start")
        monitor._poll_reconnect()
        self.assertEqual(len(worker_threads), 1)
        self.assertNotEqual(worker_threads[0], gui_thread)
        release.set()
        thread = monitor._reconnect_jobs["DMM (Digital Multimeter)"]
        self.assertTrue(thread.wait(2000))
        self.app.processEvents()
        self.assertNotIn("DMM (Digital Multimeter)", monitor._reconnect_jobs)

    def test_stale_recovery_generation_cannot_emit_reconnected(self):
        monitor, _handle = self._monitor_with_dmm()
        recovered = []
        monitor.device_reconnected.connect(recovered.append)
        monitor._disconnected_devices.add("DMM (Digital Multimeter)")
        monitor._reconnect_generations["DMM (Digital Multimeter)"] = 4
        monitor._on_reconnect_attempt_result("DMM (Digital Multimeter)", 3, True)
        self.assertEqual(recovered, [])
        self.assertIn("DMM (Digital Multimeter)", monitor._disconnected_devices)

    def test_no_disconnected_devices_runs_zero_recovery_scanners(self):
        monitor, _handle = self._monitor_with_dmm()
        monitor._disconnected_devices.clear()
        scanners = {
            "PSU (Power Supply)": MagicMock(return_value=False),
            "DMM (Digital Multimeter)": MagicMock(return_value=False),
            "Oscilloscope": MagicMock(return_value=False),
            "Audio Analyzer": MagicMock(return_value=False),
            "Microcontroller": MagicMock(return_value=False),
        }
        monitor._try_reconnect_psu = scanners["PSU (Power Supply)"]
        monitor._try_reconnect_dmm = scanners["DMM (Digital Multimeter)"]
        monitor._try_reconnect_oscilloscope = scanners["Oscilloscope"]
        monitor._try_reconnect_apx = scanners["Audio Analyzer"]
        monitor._try_reconnect_stm32 = scanners["Microcontroller"]
        monitor._poll_reconnect()
        for scanner in scanners.values():
            scanner.assert_not_called()
        self.assertEqual(monitor._reconnect_jobs, {})

    def test_registry_resume_rebinds_monitor_without_discovery(self):
        from core.stm32_commands import STM32RelayController
        prior_controller_state = (
            STM32RelayController._session_registry,
            STM32RelayController._cached_port,
            STM32RelayController._default_state_conn,
            STM32RelayController._active_screen,
        )

        def restore_controller_state():
            (registry, cached_port, connection, active_screen) = prior_controller_state
            STM32RelayController.register_session_registry(registry)
            STM32RelayController._cached_port = cached_port
            STM32RelayController._default_state_conn = connection
            STM32RelayController._active_screen = active_screen

        self.addCleanup(restore_controller_state)
        registry = InstrumentRegistry()
        handles = {}
        for key, name, handle in (
            ("psu", "PSU (Power Supply)", MagicMock()),
            ("audio_analyzer", "Audio Analyzer", MagicMock()),
            ("istj", "Microcontroller", MagicMock(is_open=True, port="COM12")),
            ("dmm", "DMM (Digital Multimeter)", MagicMock()),
            ("oscilloscope", "Oscilloscope", MagicMock()),
        ):
            handles[key] = handle
            registry.publish(key, handle, resource_name=getattr(handle, "port", None))
        monitor = DeviceMonitor(registry=registry)
        monitor._invoke_timer_owner = MagicMock(return_value=True)
        monitor._rebind_listeners_to_registry = MagicMock()
        worker = SimpleNamespace(
            device_status={}, resource_managers={}, psu_inst=None,
            dmm_connection=None, oscilloscope_connection=None,
        )
        from devices.apx_analyzer import APX_SESSION_OWNER
        with patch.object(APX_SESSION_OWNER, "snapshot", return_value=SimpleNamespace(
                handle=handles["audio_analyzer"], valid=True)):
            monitor.resume_equipment_monitoring(worker)
        monitor._rebind_listeners_to_registry.assert_called_once_with()
        monitor._invoke_timer_owner.assert_called_once_with("_start_reconnect_timer_on_owner")
        self.assertEqual(worker.device_status, {
            "PSU (Power Supply)": True, "Audio Analyzer": True,
            "Microcontroller": True, "DMM (Digital Multimeter)": True,
            "Oscilloscope": True,
        })
        self.assertEqual(monitor._disconnected_devices, set())
        self.assertIs(worker.dmm_connection, handles["dmm"])
        recoveries = [
            MagicMock(return_value=False) for _ in range(5)
        ]
        (monitor._try_reconnect_psu, monitor._try_reconnect_apx,
         monitor._try_reconnect_stm32, monitor._try_reconnect_dmm,
         monitor._try_reconnect_oscilloscope) = recoveries
        monitor._poll_reconnect()
        for recovery in recoveries:
            recovery.assert_not_called()

    def test_self_test_refresh_publishes_scope_with_its_opening_resource_manager(self):
        from core import dmm_reader
        prior_dmm_handle = dmm_reader._dmm
        self.addCleanup(lambda: setattr(dmm_reader, "_dmm", prior_dmm_handle))
        registry = InstrumentRegistry()
        psu = MagicMock()
        psu.resource_name = "USB0::RIGOL::DP832::INSTR"
        psu.query.side_effect = lambda command: (
            "RIGOL TECHNOLOGIES,DP832,PSU001,1.0" if command == "*IDN?" else "OFF"
        )
        dmm = MagicMock()
        dmm.resource_name = "USB0::RIGOL::DM3068::INSTR"
        dmm.query.return_value = "RIGOL TECHNOLOGIES,DM3068,DMM001,1.0"
        shared_scan_rm = object()
        registry.publish("psu", psu, resource_name=psu.resource_name,
                         identity="RIGOL,DP832,PSU001,1.0", resource_manager=object())
        registry.publish("dmm", dmm, resource_name=dmm.resource_name,
                         identity="RIGOL,DM3068,DMM001,1.0", resource_manager=object())
        registry.mark_disconnected("oscilloscope", "USB removal", clear_handle=True)

        monitor = DeviceMonitor(registry=registry)
        self.addCleanup(lambda: monitor._reconnect_timer.stop())
        monitor._remove_dead_listener = MagicMock(return_value=True)
        monitor._start = MagicMock(return_value=True)
        monitor._ensure_psu_listener = MagicMock(return_value=True)
        monitor._ensure_dmm_listener = MagicMock(return_value=True)
        monitor._listeners = []
        worker = SimpleNamespace(
            psu_inst=psu, dmm_connection=dmm, oscilloscope_connection=None,
            device_status={}, resource_managers={"shared_scan": shared_scan_rm},
            device_identities={},
        )

        scope_handle = MagicMock()
        scope_handle.resource_name = "USB0::TEK::TBS1072C::INSTR"
        scope_rm = object()
        identification = SimpleNamespace(
            manufacturer="TEKTRONIX", model="TBS1072C",
            serial_number="SCOPE001", firmware_version="1.0",
        )
        scope_connection = MagicMock()
        scope_connection.discover_and_connect.return_value = True
        scope_connection.instrument = scope_handle
        scope_connection.rm = scope_rm
        scope_connection.resource_string = scope_handle.resource_name
        scope_connection.identification = identification

        with patch("devices.oscilloscope_connection.OscilloscopeConnection",
                   return_value=scope_connection), \
             patch("devices.apx_analyzer.apx_session_health",
                   return_value=("unavailable", None, None)):
            monitor.refresh_for_self_test(worker)

        session = registry.get("oscilloscope")
        self.assertTrue(session.connected)
        self.assertIs(session.handle, scope_handle)
        self.assertIs(session.resource_manager, scope_rm)
        self.assertIsNot(session.resource_manager, shared_scan_rm)
        self.assertEqual(session.resource_manager_owner,
                         "DeviceMonitor.refresh_for_self_test")
        self.assertIs(worker.oscilloscope_connection, scope_handle)

    def test_reconnect_event_is_emitted_once_after_listener_handoff(self):
        monitor, handle = self._monitor_with_dmm()
        ui_name = "DMM (Digital Multimeter)"
        monitor._disconnected_devices.add(ui_name)
        monitor._listeners.append(SimpleNamespace(
            device_type=__import__("devices.device_types", fromlist=["DeviceType"]).DeviceType.DMM,
            resource=handle, isRunning=lambda: True, _running=True,
        ))
        events = []
        monitor.device_reconnected.connect(events.append)
        self.assertTrue(monitor._complete_reconnect_after_listener_handoff(ui_name))
        self.assertFalse(monitor._complete_reconnect_after_listener_handoff(ui_name))
        self.assertEqual(events, [ui_name])
        self.assertTrue(monitor._worker.device_status[ui_name])

    def test_win32_notification_api_uses_pointer_sized_handles(self):
        class ApiFunction:
            def __init__(self, result):
                self.argtypes = None
                self.restype = None
                self.result = result
                self.args = None
                self.call_count = 0

            def __call__(self, *args):
                self.call_count += 1
                self.args = args
                return self.result

        register = ApiFunction(1)
        unregister = ApiFunction(1)
        user32 = SimpleNamespace(
            RegisterDeviceNotificationW=register,
            UnregisterDeviceNotification=unregister,
        )
        _configure_device_notification_apis(user32)
        self.assertEqual(register.argtypes[0].__name__, "c_void_p")
        self.assertEqual(unregister.argtypes[0].__name__, "c_void_p")
        self.assertEqual(unregister.restype, __import__("ctypes").wintypes.BOOL)

        bridge = WindowsUsbDeviceNotifications.__new__(WindowsUsbDeviceNotifications)
        bridge._app = SimpleNamespace(removeNativeEventFilter=MagicMock())
        bridge._notification = 0x1_23456789
        bridge._installed = True
        bridge._lock = __import__("threading").RLock()
        from unittest.mock import patch
        import ctypes
        with patch.object(ctypes, "WinDLL", return_value=user32, create=True):
            self.assertTrue(bridge.close())
            self.assertTrue(bridge.close())
        self.assertEqual(unregister.args[0].value, 0x1_23456789)
        self.assertEqual(unregister.call_count, 1)
        self.assertIsNone(bridge._notification)

    def test_failed_pnp_unregister_retains_handle_for_later_cleanup(self):
        class ApiFunction:
            def __init__(self, results):
                self.argtypes = None
                self.restype = None
                self.results = iter(results)
                self.args = []

            def __call__(self, *args):
                self.args.append(args)
                return next(self.results)

        unregister = ApiFunction([0, 1])
        user32 = SimpleNamespace(
            RegisterDeviceNotificationW=ApiFunction([1]),
            UnregisterDeviceNotification=unregister,
        )
        bridge = WindowsUsbDeviceNotifications.__new__(WindowsUsbDeviceNotifications)
        bridge._app = SimpleNamespace(removeNativeEventFilter=MagicMock())
        bridge._notification = 0x1_23456789
        bridge._installed = True
        bridge._lock = __import__("threading").RLock()

        import ctypes
        from unittest.mock import patch
        with patch.object(ctypes, "WinDLL", return_value=user32, create=True), \
             patch.object(ctypes, "get_last_error", return_value=5), \
             patch.object(ctypes, "WinError", side_effect=OSError("unregister failed"), create=True):
            with self.assertRaisesRegex(OSError, "unregister failed"):
                bridge.close()
            self.assertEqual(bridge._notification, 0x1_23456789)
            self.assertTrue(bridge.close())

        self.assertEqual(len(unregister.args), 2)
        self.assertEqual([call[0].value for call in unregister.args], [0x1_23456789] * 2)
        self.assertIsNone(bridge._notification)

    def test_only_disconnected_device_strategy_is_dispatched(self):
        monitor, _handle = self._monitor_with_dmm()
        names = {
            "PSU (Power Supply)": "_try_reconnect_psu",
            "DMM (Digital Multimeter)": "_try_reconnect_dmm",
            "Oscilloscope": "_try_reconnect_oscilloscope",
            "Audio Analyzer": "_try_reconnect_apx",
            "Microcontroller": "_try_reconnect_stm32",
        }
        scanners = {name: MagicMock(return_value=False) for name in names}
        for name, attribute in names.items():
            setattr(monitor, attribute, scanners[name])
        target = "DMM (Digital Multimeter)"
        monitor._disconnected_devices = {target}
        monitor._retry_due[target] = 0
        monitor._poll_reconnect()
        thread = monitor._reconnect_jobs[target]
        self.assertTrue(thread.wait(2000))
        for _ in range(10):
            self.app.processEvents()
            if target not in monitor._reconnect_jobs:
                break
            time.sleep(0.01)
        for name, scanner in scanners.items():
            if name == target:
                scanner.assert_called_once()
            else:
                scanner.assert_not_called()

    def test_reconnect_waits_for_that_devices_old_session_cleanup(self):
        monitor, _ = self._monitor_with_dmm()
        scanner = MagicMock(return_value=False)
        monitor._try_reconnect_dmm = scanner
        target = "DMM (Digital Multimeter)"
        monitor._disconnected_devices = {target}
        monitor._retry_due[target] = 0
        cleanup = SimpleNamespace(isRunning=lambda: True)
        monitor._removal_jobs[target] = cleanup
        monitor._poll_reconnect()
        scanner.assert_not_called()
        self.assertEqual(monitor._reconnect_jobs, {})

    def test_failed_recovery_keeps_retrying_with_capped_backoff(self):
        monitor, _handle = self._monitor_with_dmm()
        ui_name = "DMM (Digital Multimeter)"
        monitor._disconnected_devices.add(ui_name)
        monitor._reconnect_generations[ui_name] = 2
        delays = []
        for expected_attempt in range(1, 7):
            monitor._on_reconnect_attempt_result(ui_name, 2, False)
            self.assertEqual(monitor._retry_attempts[ui_name], expected_attempt)
            delays.append(monitor._retry_due[ui_name] - __import__("time").monotonic())
        self.assertEqual(len(monitor._disconnected_devices), 1)
        self.assertEqual(monitor._retry_backoff_seconds, (1.0, 2.0, 3.0))
        self.assertTrue(all(delay > 2.8 for delay in delays[-2:]))

    def test_reinsertion_invalidates_an_older_recovery_generation(self):
        monitor, _handle = self._monitor_with_dmm()
        ui_name = "DMM (Digital Multimeter)"
        monitor._disconnected_devices.add(ui_name)
        monitor._reconnect_generations[ui_name] = 4
        monitor._poll_reconnect = MagicMock()
        monitor.handle_usb_device_change("arrived", "DMM", "USB#VID_1AB1&PID_0C94")
        new_generation = monitor._reconnect_generations[ui_name]
        self.assertGreater(new_generation, 4)
        monitor._on_reconnect_attempt_result(ui_name, 4, True)
        self.assertIn(ui_name, monitor._disconnected_devices)

    def test_dmm_recovery_tries_saved_address_then_filtered_candidate(self):
        monitor = DeviceMonitor()
        monitor._monitoring_active = True
        manager = MagicMock()
        saved = "USB0::0x1AB1::0x0C94::OLD::INSTR"
        replacement_address = "USB0::0x1AB1::0x0C94::NEW::INSTR"
        manager.list_resources.return_value = (replacement_address,)
        rejected, replacement = MagicMock(), MagicMock()
        rejected.query.side_effect = OSError("VI_ERROR_IO")
        replacement.query.return_value = "RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0"
        manager.open_resource.side_effect = [rejected, replacement]
        old = MagicMock()
        old.resource_name = saved
        monitor.registry.publish("dmm", old, resource_name=saved, resource_manager=manager)
        monitor.registry.mark_disconnected("dmm", "test removal")
        monitor._worker = SimpleNamespace(
            dmm_connection=None, device_status={"DMM (Digital Multimeter)": False},
        )
        monitor._ensure_dmm_listener = MagicMock()

        from core import dmm_reader
        old_reader_handle = dmm_reader._dmm
        self.addCleanup(setattr, dmm_reader, "_dmm", old_reader_handle)

        self.assertTrue(monitor._try_reconnect_dmm())
        self.assertEqual(
            [call.args[0] for call in manager.open_resource.call_args_list],
            [saved, replacement_address],
        )
        manager.list_resources.assert_called_once_with(
            "USB?*::0x1AB1::0x0C94::*::INSTR"
        )
        self.assertIs(monitor.registry.get("dmm").handle, replacement)
        self.assertIs(monitor._worker.dmm_connection, replacement)
        self.assertIs(dmm_reader._dmm, replacement)
        monitor._ensure_dmm_listener.assert_called_once_with(replacement)
        rejected.close.assert_called_once_with()

    def test_equipment_self_test_psu_query_uses_shared_targeted_recovery(self):
        from screens.equipment_self_check_screen import SelfTestWorker

        old = MagicMock()
        old.resource_name = "USB0::0x1AB1::0x0E11::DP832-MOCK::INSTR"
        old.query.side_effect = OSError("VI_ERROR_IO: USBTMC removed")
        replacement = MagicMock()
        replacement.resource_name = old.resource_name
        replacement.query.side_effect = [
            "RIGOL TECHNOLOGIES,DP832,MOCK,1.0", "ON",
        ]
        manager = MagicMock()
        registry = InstrumentRegistry()
        registry.publish(
            "psu", old, resource_name=old.resource_name,
            identity="RIGOL TECHNOLOGIES,DP832,MOCK,1.0",
            resource_manager=manager, resource_manager_owner="DeviceMonitor",
        )
        monitor = DeviceMonitor(registry=registry)
        monitor._monitoring_active = True
        monitor._self_test_status_suppressed = True
        monitor._worker = SimpleNamespace(
            psu_inst=old, resource_managers={"psu": manager},
            device_status={"PSU (Power Supply)": True},
        )
        worker = SelfTestWorker("PSU (Power Supply)", False, [], [], monitor=monitor)
        worker.psu.bind_session(
            old, manager, owner="DeviceMonitor", io_lock=monitor._psu_lock,
        )
        manager.open_resource.return_value = replacement
        self.addCleanup(lambda: monitor._reconnect_timer.stop())

        with patch("pyvisa.ResourceManager") as create_rm, \
             patch.object(monitor, "_ensure_psu_listener") as listener_handoff:
            result = worker.psu.psu_send_command(":OUTP? CH1")

        self.assertEqual(result, "ON")
        self.assertIs(registry.get("psu").handle, replacement)
        self.assertIs(worker.psu.psu_inst, replacement)
        self.assertIs(monitor._worker.psu_inst, replacement)
        self.assertIs(registry.get("psu").resource_manager, manager)
        self.assertIs(registry.get("psu").io_lock, monitor._psu_lock)
        self.assertEqual(registry.get("psu").resource_manager_owner, "DeviceMonitor")
        old.close.assert_called_once_with()
        manager.open_resource.assert_called_once_with(old.resource_name, timeout=3000)
        manager.list_resources.assert_not_called()
        create_rm.assert_not_called()
        replacement.write.assert_not_called()
        self.assertEqual(
            [call.args[0] for call in replacement.query.call_args_list],
            ["*IDN?", ":OUTP? CH1"],
        )
        listener_handoff.assert_not_called()
        self.assertTrue(monitor._psu_ui_reconnected_pending)

    def test_equipment_psu_preflight_recovers_registry_invalidated_session_before_io(self):
        from screens.equipment_self_check_screen import SelfTestWorker

        old = MagicMock()
        resource = "USB0::0x1AB1::0x0E11::DP832-MOCK::INSTR"
        old.resource_name = resource
        replacement = MagicMock()
        replacement.resource_name = resource
        replacement.query.side_effect = [
            "RIGOL TECHNOLOGIES,DP832,MOCK,1.0", "ON",
        ]
        manager = MagicMock()
        registry = InstrumentRegistry()
        registry.publish(
            "psu", old, resource_name=resource,
            identity="RIGOL TECHNOLOGIES,DP832,MOCK,1.0",
            resource_manager=manager, resource_manager_owner="DeviceMonitor",
        )
        monitor = DeviceMonitor(registry=registry)
        monitor._monitoring_active = True
        monitor._self_test_status_suppressed = True
        monitor._worker = SimpleNamespace(
            psu_inst=old, resource_managers={"psu": manager},
            device_status={"PSU (Power Supply)": True},
        )
        worker = SelfTestWorker("PSU (Power Supply)", False, [], [], monitor=monitor)
        worker.psu.bind_session(old, manager, owner="DeviceMonitor", io_lock=monitor._psu_lock)
        registry.mark_disconnected("psu", "USB removal", clear_handle=True)
        manager.open_resource.return_value = replacement
        self.addCleanup(lambda: monitor._reconnect_timer.stop())

        with patch("pyvisa.ResourceManager") as create_rm, \
             patch.object(monitor, "_ensure_psu_listener") as listener_handoff:
            self.assertEqual(worker.psu.psu_send_command(":OUTP? CH1"), "ON")

        old.query.assert_not_called()
        old.close.assert_called_once_with()
        manager.open_resource.assert_called_once_with(resource, timeout=3000)
        create_rm.assert_not_called()
        self.assertIs(registry.get("psu").handle, replacement)
        self.assertIs(worker.psu.psu_inst, replacement)
        listener_handoff.assert_not_called()
        self.assertTrue(monitor._psu_ui_reconnected_pending)

    def test_each_disconnected_device_dispatches_only_its_own_strategy(self):
        strategies = {
            "PSU (Power Supply)": "_try_reconnect_psu",
            "DMM (Digital Multimeter)": "_try_reconnect_dmm",
            "Oscilloscope": "_try_reconnect_oscilloscope",
            "Audio Analyzer": "_try_reconnect_apx",
            "Microcontroller": "_try_reconnect_stm32",
        }
        for target, method in strategies.items():
            with self.subTest(target=target):
                monitor, _ = self._monitor_with_dmm()
                scanners = {name: MagicMock(return_value=False) for name in strategies}
                for name, attr in strategies.items():
                    setattr(monitor, attr, scanners[name])
                monitor._disconnected_devices = {target}
                monitor._retry_due[target] = 0
                monitor._poll_reconnect()
                thread = monitor._reconnect_jobs[target]
                self.assertTrue(thread.wait(2000))
                for _ in range(10):
                    self.app.processEvents()
                    if target not in monitor._reconnect_jobs:
                        break
                    time.sleep(0.01)
                for name, scanner in scanners.items():
                    if name == target:
                        scanner.assert_called_once()
                    else:
                        scanner.assert_not_called()

    def test_two_disconnected_instruments_have_independent_recovery_locks(self):
        monitor, _ = self._monitor_with_dmm()
        self.assertIsNot(monitor._device_recovery_locks["psu"],
                         monitor._device_recovery_locks["dmm"])
        entered = {name: threading.Event() for name in ("PSU (Power Supply)", "DMM (Digital Multimeter)")}
        release = threading.Event()

        def recover(name):
            entered[name].set()
            release.wait(2)
            return False

        monitor._try_reconnect_psu = lambda: recover("PSU (Power Supply)")
        monitor._try_reconnect_dmm = lambda: recover("DMM (Digital Multimeter)")
        monitor._disconnected_devices = set(entered)
        for name in entered:
            monitor._retry_due[name] = 0
        monitor._poll_reconnect()
        try:
            self.assertTrue(entered["PSU (Power Supply)"].wait(1))
            self.assertTrue(entered["DMM (Digital Multimeter)"].wait(1))
        finally:
            release.set()
        for thread in tuple(monitor._reconnect_jobs.values()):
            self.assertTrue(thread.wait(2000))

    def test_leaving_equipment_monitor_stops_timer_and_unregisters_pnp(self):
        monitor, _handle = self._monitor_with_dmm()
        bridge, host = MagicMock(), MagicMock()
        bridge.close.return_value = True
        monitor._windows_device_notifications = bridge
        monitor._pnp_notification_window = host
        monitor._reconnect_timer.start()
        monitor._stop_presence_monitoring_on_owner()
        self.assertFalse(monitor._monitoring_active)
        self.assertFalse(monitor._reconnect_timer.isActive())
        bridge.close.assert_called_once_with()
        host.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
