"""Equipment Self Test adapters to the established shared recovery owners."""

import threading
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.relay_state_tracker import RelayStateTracker
from core.stm32_commands import STM32RelayController
from devices.device_types import DeviceType
from screens.equipment_self_check_screen import SelfTestWorker


class EquipmentRecoveryIntegrationTests(unittest.TestCase):
    def setUp(self):
        RelayStateTracker.clear()

    def tearDown(self):
        RelayStateTracker.clear()

    def test_equipment_relay_acknowledgements_use_shared_tracker(self):
        from core import relay_hooks

        relay_hooks.remove_relay_hooks()
        original = STM32RelayController.send_with_retry_self_test
        worker = SelfTestWorker("Microcontroller", False, [], [], monitor=None)
        try:
            with patch.object(
                STM32RelayController, "send_with_retry_self_test", return_value=True
            ):
                relay_hooks.install_relay_hooks(worker)
                self.assertTrue(
                    STM32RelayController.send_with_retry_self_test(
                        STM32RelayController.set_j23_on
                    )
                )
                self.assertEqual(RelayStateTracker.snapshot(), {"j23": "ON"})
        finally:
            relay_hooks.remove_relay_hooks()
            # Restore the test's patched method if the mock replaced it.
            STM32RelayController.send_with_retry_self_test = original

    def test_failed_equipment_relay_is_not_recorded(self):
        from core import relay_hooks

        relay_hooks.remove_relay_hooks()
        original = STM32RelayController.send_with_retry_self_test
        worker = SelfTestWorker("Microcontroller", False, [], [], monitor=None)
        try:
            with patch.object(
                STM32RelayController, "send_with_retry_self_test", return_value=False
            ):
                relay_hooks.install_relay_hooks(worker)
                self.assertFalse(
                    STM32RelayController.send_with_retry_self_test(
                        STM32RelayController.set_j23_on
                    )
                )
                self.assertEqual(RelayStateTracker.snapshot(), {})
        finally:
            relay_hooks.remove_relay_hooks()
            STM32RelayController.send_with_retry_self_test = original

    def test_ch3_loss_restore_uses_shared_tracker_once(self):
        worker = SelfTestWorker("Microcontroller", False, [], [], monitor=None)
        with patch.object(RelayStateTracker, "restore_all", return_value=True) as restore:
            self.assertTrue(worker._restore_equipment_relay_snapshot())
        restore.assert_called_once_with(worker, delay=0.1, readiness_confirmed=True)

    def test_ch3_off_recovery_restores_shared_snapshot_after_sync(self):
        worker = SelfTestWorker("Microcontroller", False, [], [], monitor=None)
        events = []

        class PSUHandle:
            def query(self, command):
                events.append(("psu-query", command))
                return "RIGOL TECHNOLOGIES,DP832,MOCK,1.0"

        worker.psu.psu_inst = PSUHandle()
        ch3_readbacks = iter(("OFF", "ON"))
        worker.psu.psu_send_command = lambda command: (
            events.append(("psu-command", command)) or next(ch3_readbacks)
        )
        worker.psu.worker_ch3_5v = lambda: events.append(("ch3-on",))
        worker._queue_popup = lambda *args, **kwargs: (
            events.append(("popup",)), kwargs["callback"](1, None)
        )
        worker._restore_equipment_relay_snapshot = lambda: (
            events.append(("restore-snapshot",)) or True
        )

        sync_results = iter((False, True))

        def sync():
            events.append(("sync",))
            return next(sync_results)

        old_screen = STM32RelayController._active_screen
        STM32RelayController.register_screen(worker)
        with patch.object(
            STM32RelayController, "sync", side_effect=sync,
        ), patch.object(STM32RelayController, "_last_sync_rx_empty", False):
            try:
                result = STM32RelayController._handle_relay_failure_smart("set_j23_on")
            finally:
                STM32RelayController.register_screen(old_screen)

        self.assertEqual(result, "retry")
        self.assertEqual(events.count(("restore-snapshot",)), 1)
        self.assertLess(events.index(("ch3-on",)), events.index(("restore-snapshot",)))
        self.assertLess(events.index(("sync",)), events.index(("restore-snapshot",)))

    def test_istj_adapter_accepts_already_synced_and_keeps_abort_clear(self):
        worker = SelfTestWorker("Microcontroller", False, [], [], monitor=None)
        with patch.object(
            STM32RelayController, "recover_and_sync_once", return_value="SYNC_CONFIRMED"
        ) as recover:
            self.assertEqual(worker._recover_istj_after_retry("set_j23_on"), "retry")
        recover.assert_called_once_with(worker, abort_event=worker.abort_event)
        self.assertFalse(worker.abort_event.is_set())

    def test_istj_adapter_does_not_turn_failure_into_abort(self):
        worker = SelfTestWorker("Microcontroller", False, [], [], monitor=None)
        with patch.object(
            STM32RelayController, "recover_and_sync_once", return_value="CONTROLLER_UNAVAILABLE"
        ):
            self.assertEqual(
                worker._recover_istj_after_retry("set_j23_on"), "recovery_failed"
            )
        self.assertFalse(worker.abort_event.is_set())

    def test_istj_recovery_uses_sync_response_as_readiness(self):
        readiness = {
            "status": "SYNC_CONFIRMED",
            "port": "COM11",
            "error": "",
        }
        with patch.object(
            STM32RelayController, "prepare_and_sync", return_value=readiness,
        ) as prepare, patch("core.stm32_commands.time.sleep"):
            result = STM32RelayController._recover_and_sync_polling(
                readiness_timeout=0, poll_interval=0,
            )

        self.assertEqual(result, "SYNC_CONFIRMED")
        self.assertNotIn("resync_on_empty", prepare.call_args.kwargs)

    def test_istj_unavailable_with_healthy_psu_does_not_reconnect_psu(self):
        worker = SelfTestWorker("Microcontroller", False, [], [], monitor=None)
        worker.psu.psu_inst = object()
        with patch.object(
            worker, "_equipment_psu_transaction", return_value=("ON", "OFF")
        ), patch.object(
            STM32RelayController, "recover_and_sync_once",
            return_value="CONTROLLER_UNAVAILABLE",
        ), patch.object(worker.psu, "_background_reconnect") as reconnect:
            self.assertEqual(worker._recover_relay_failure("set_j51_off"), "prompt")
        reconnect.assert_not_called()
        self.assertFalse(worker.abort_event.is_set())

    def test_ch3_off_recovery_syncs_then_restores_shared_tracker(self):
        worker = SelfTestWorker("Microcontroller", False, [], [], monitor=None)
        events = []
        worker._equipment_psu_transaction = lambda operation, **_kwargs: operation(
            SimpleNamespace(
                write=lambda command: events.append(("write", command)),
                query=lambda command: events.append(("query", command)) or "ON",
            )
        )
        worker.psu.configure_channel = lambda channel, voltage, current: events.append(
            ("configure_channel", channel, voltage, current)
        )
        worker._restore_equipment_relay_snapshot = lambda: events.append(("restore",)) or True
        with patch.object(
            worker, "_inspect_equipment_psu_for_relay_recovery",
            return_value=(True, "OFF", "OFF"),
        ), patch.object(
            STM32RelayController, "recover_and_sync_once", return_value="SYNC_CONFIRMED"
        ) as sync:
            self.assertEqual(worker._recover_relay_failure("set_j51_off"), "retry")
        sync.assert_called_once_with(worker, abort_event=worker.abort_event)
        self.assertEqual(events[-1], ("restore",))
        self.assertTrue(worker._relay_recovery_pending_current_command)

    def test_equipment_ch3_recovery_arms_ocp_before_output_and_verifies_on(self):
        worker = SelfTestWorker("Microcontroller", False, [], [], monitor=None)
        events = []
        states = iter(("OFF", "ON"))
        worker._equipment_psu_transaction = lambda operation, **_kwargs: operation(
            SimpleNamespace(
                write=lambda command: events.append(command),
                query=lambda command: events.append(command) or next(states),
            )
        )

        worker._enable_equipment_ch3()

        self.assertLess(events.index("SOUR3:CURR:PROT 1.2"), events.index(":OUTP CH3,ON"))
        self.assertLess(events.index("SOUR3:CURR:PROT:STAT ON"), events.index(":OUTP CH3,ON"))
        self.assertLess(events.index("SOUR3:CURR:PROT:CLE"), events.index(":OUTP CH3,ON"))
        self.assertEqual(events[-1], ":OUTP? CH3")

    def test_equipment_ch3_already_on_still_rearms_ocp(self):
        worker = SelfTestWorker("Microcontroller", False, [], [], monitor=None)
        events = []
        worker._equipment_psu_transaction = lambda operation, **_kwargs: operation(
            SimpleNamespace(
                write=lambda command: events.append(command),
                query=lambda command: events.append(command) or "ON",
            )
        )

        worker._enable_equipment_ch3()

        self.assertIn("SOUR3:CURR:PROT 1.2", events)
        self.assertIn("SOUR3:CURR:PROT:STAT ON", events)
        self.assertNotIn("SOUR3:VOLT 5.0", events)
        self.assertNotIn(":OUTP CH3,ON", events)

    def test_equipment_ch1_restoration_arms_ocp_before_output(self):
        worker = SelfTestWorker("Microcontroller", False, [], [], monitor=None)
        worker._relay_recovery_pending_current_command = True
        worker._pending_ch1_restore_after_relay = True
        events = []
        worker._equipment_psu_transaction = lambda operation, **_kwargs: operation(
            SimpleNamespace(
                write=lambda command: events.append(command),
                query=lambda command: events.append(command) or "ON",
            )
        )

        self.assertTrue(worker._finish_recovered_relay_operation())

        self.assertLess(events.index("SOUR1:CURR:PROT 2.8"), events.index(":OUTP CH1,ON"))
        self.assertLess(events.index("SOUR1:CURR:PROT:STAT ON"), events.index(":OUTP CH1,ON"))
        self.assertLess(events.index("SOUR1:CURR:PROT:CLE"), events.index(":OUTP CH1,ON"))
        self.assertEqual(events[-1], ":OUTP? CH1")

    def test_unacknowledged_equipment_relay_does_not_become_success(self):
        worker = SelfTestWorker("Microcontroller", False, [], [], monitor=None)
        worker._recover_relay_failure = lambda _name: "recovery_failed"
        def set_j51_off():
            return False
        original_screen = STM32RelayController._active_screen
        STM32RelayController.register_screen(worker)
        try:
            with patch("core.stm32_commands.time.sleep"):
                self.assertFalse(
                    STM32RelayController.send_with_retry_self_test(
                        set_j51_off, retries=1,
                    )
                )
        finally:
            STM32RelayController.register_screen(original_screen)
        self.assertFalse(worker.abort_event.is_set())

    def test_interrupted_j51_off_requires_its_own_ack_after_recovery(self):
        worker = SelfTestWorker("Microcontroller", False, [], [], monitor=None)
        attempts = iter((False, True))
        command_calls = []
        def set_j51_off():
            command_calls.append("set_j51_off")
            return next(attempts)
        worker._recover_relay_failure = lambda _name: "retry"
        worker._relay_recovery_pending_current_command = True
        worker._relay_recovery_resume_pending = True
        worker._pending_ch1_restore_after_relay = False
        original_screen = STM32RelayController._active_screen
        STM32RelayController.register_screen(worker)
        try:
            with patch("core.stm32_commands.time.sleep"):
                self.assertTrue(
                    STM32RelayController.send_with_retry_self_test(
                        set_j51_off, retries=1,
                    )
                )
        finally:
            STM32RelayController.register_screen(original_screen)
        self.assertEqual(command_calls, ["set_j51_off", "set_j51_off"])
        self.assertEqual(RelayStateTracker.snapshot(), {"j51": "OFF"})

    def test_dmm_binding_uses_monitor_registry_publisher(self):
        registry = object()
        publisher = Mock()
        listener_state = Mock()
        monitor = SimpleNamespace(
            registry=registry,
            publish_run_all_dmm_session=publisher,
            dmm_listener_diagnostics=listener_state,
        )
        worker = SelfTestWorker("DMM (Digital Multimeter)", False, [], [], monitor=monitor)
        with patch("core.dmm_reader.bind_instrument_registry", return_value=True) as bind:
            self.assertTrue(worker._bind_dmm_registry_session())
        bind.assert_called_once_with(
            registry, session_publisher=publisher,
            listener_state_provider=listener_state,
        )

    def test_scope_handback_publishes_recovered_scope_without_other_device_io(self):
        handle = SimpleNamespace(resource_name="USB::TEK::INSTR")
        session = SimpleNamespace(
            identity="TEKTRONIX,TBS1072C,123,1.0", resource_manager=object(),
            resource_manager_owner="DeviceMonitor",
        )
        registry = Mock()
        registry.get.return_value = session
        monitor = SimpleNamespace(
            registry=registry,
            _worker=SimpleNamespace(device_status={"Oscilloscope": False}),
            _listeners=[], _tracked_instance_ids={}, _disconnected_devices=set(),
            _remove_dead_listener=Mock(), _start=Mock(),
        )
        worker = SelfTestWorker("Oscilloscope", False, [], [], monitor=monitor)
        messages = []
        worker.log_signal.connect(lambda message, _error: messages.append(message))
        worker.osc_conn = SimpleNamespace(
            instrument=handle, resource_string="USB::TEK::INSTR",
            rm=session.resource_manager, get_identification=lambda: None,
        )
        terminal = StringIO()
        with patch.object(worker, "_handback_dmm"):
            with redirect_stdout(terminal):
                worker._handback_oscilloscope()
        self.assertFalse(any("Oscilloscope handle returned" in message for message in messages))
        self.assertIn("[HANDBACK] Oscilloscope handle returned to DeviceMonitor ✓", terminal.getvalue())
        registry.publish.assert_called_once_with(
            "oscilloscope", handle,
            resource_name="USB::TEK::INSTR", identity=session.identity,
            resource_manager=session.resource_manager,
            resource_manager_owner="DeviceMonitor",
        )
        monitor._start.assert_called_once()
        self.assertTrue(monitor._worker.device_status["Oscilloscope"])

    def test_dmm_handback_is_idempotent_after_result_resume(self):
        import core.dmm_reader as dmm_reader

        original_dmm = dmm_reader._dmm
        instrument = SimpleNamespace(write=Mock(), query=Mock(return_value="RIGOL,DM3068,1,1"))
        dmm_reader._dmm = instrument
        session = SimpleNamespace(connected=True, handle=instrument)
        registry = SimpleNamespace(get=Mock(return_value=session))
        monitor_worker = SimpleNamespace(dmm_connection=instrument, device_status={})
        monitor = SimpleNamespace(
            _worker=monitor_worker, registry=registry,
            _remove_dead_listener=Mock(return_value=True),
            _start=Mock(), _tracked_instance_ids={}, _disconnected_devices=set(),
        )
        worker = SelfTestWorker("Oscilloscope", False, [], [], monitor=monitor)
        messages = []
        worker.log_signal.connect(lambda message, _error: messages.append(message))
        try:
            terminal = StringIO()
            with patch("devices.device_listeners.DMMListener", return_value=object()) as listener:
                with redirect_stdout(terminal):
                    worker._handback_dmm()
                    worker._handback_dmm()  # completion resume can invoke the handback hook again
            monitor._remove_dead_listener.assert_called_once_with(DeviceType.DMM)
            monitor._start.assert_called_once()
            listener.assert_called_once_with(instrument)
            instrument.write.assert_called_once_with("*CLS")
            instrument.query.assert_called_once_with("*IDN?")
            self.assertFalse(any("DMM handle returned" in message for message in messages))
            self.assertEqual(
                terminal.getvalue().count("[HANDBACK] DMM handle returned to DeviceMonitor ✓"), 1,
            )
        finally:
            dmm_reader._dmm = original_dmm

    def test_scope_handback_keeps_canonical_identity_and_generation_for_same_handle(self):
        from devices.instrument_registry import InstrumentRegistry
        from devices.oscilloscope_connection import OscilloscopeIdentification

        handle = SimpleNamespace(resource_name="USB::TEK::INSTR")
        resource_manager = object()
        registry = InstrumentRegistry()
        initial = registry.publish(
            "oscilloscope", handle, resource_name=handle.resource_name,
            identity="TEKTRONIX,TBS1072C,123,1.0",
            resource_manager=resource_manager,
            resource_manager_owner="ConnectionWorker VISA scan",
        )
        monitor = SimpleNamespace(
            registry=registry,
            _worker=SimpleNamespace(device_status={"Oscilloscope": True}),
            _listeners=[], _tracked_instance_ids={}, _disconnected_devices=set(),
            _remove_dead_listener=Mock(), _start=Mock(),
        )
        worker = SelfTestWorker("Oscilloscope", False, [], [], monitor=monitor)
        worker.instrument_registry = registry
        worker.osc_conn = SimpleNamespace(
            instrument=handle, resource_string=handle.resource_name,
            rm=resource_manager,
            get_identification=lambda: OscilloscopeIdentification(
                "TEKTRONIX", "TBS1072C", "123", "1.0",
            ),
        )
        with patch.object(worker, "_handback_dmm"):
            worker._handback_oscilloscope()

        current = registry.get("oscilloscope")
        self.assertIs(current.handle, handle)
        self.assertEqual(current.generation, initial.generation)
        self.assertEqual(current.identity, "TEKTRONIX,TBS1072C,123,1.0")


if __name__ == "__main__":
    unittest.main()
