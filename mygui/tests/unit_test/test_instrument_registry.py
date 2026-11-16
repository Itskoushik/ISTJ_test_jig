"""Hardware-free tests for the Run All instrument session registry."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from devices.device_monitor import DeviceMonitor
from devices.instrument_registry import InstrumentRegistry
from devices.device_listeners import DeviceListener
from devices.device_types import DeviceType


class InstrumentRegistryTests(unittest.TestCase):
    def setUp(self):
        self.registry = InstrumentRegistry()

    def test_publish_tracks_handle_metadata_lock_and_generation(self):
        handle = MagicMock()
        lock = object()
        rm = object()

        session = self.registry.publish(
            "scope", handle, resource_name="USB::MOCK",
            identity="MOCK,TBS", resource_manager=rm,
            resource_manager_owner="test", io_lock=lock,
        )

        self.assertTrue(session.connected)
        self.assertIs(session.handle, handle)
        self.assertEqual(session.resource_name, "USB::MOCK")
        self.assertEqual(session.identity, "MOCK,TBS")
        self.assertIs(session.resource_manager, rm)
        self.assertIs(session.io_lock, lock)
        self.assertEqual(session.generation, 1)

    def test_stale_recovery_candidate_cannot_replace_newer_session(self):
        old_handle = MagicMock()
        current = self.registry.publish("psu", old_handle)
        new_handle = MagicMock()
        self.registry.publish("psu", new_handle,
                              expected_generation=current.generation)

        stale = self.registry.publish("psu", MagicMock(),
                                      expected_generation=current.generation)

        self.assertIsNone(stale)
        self.assertIs(self.registry.get("psu").handle, new_handle)
        self.assertEqual(self.registry.get("psu").generation, 2)

    def test_disconnected_session_can_be_republished_after_recovery(self):
        old_handle = MagicMock()
        self.registry.publish("dmm", old_handle)
        disconnected = self.registry.mark_disconnected("dmm", "mock failure")
        new_handle = MagicMock()

        recovered = self.registry.publish("dmm", new_handle)

        self.assertFalse(disconnected.connected)
        self.assertEqual(disconnected.last_error, "mock failure")
        self.assertTrue(recovered.connected)
        self.assertIs(recovered.handle, new_handle)
        self.assertGreater(recovered.generation, disconnected.generation)

    def test_snapshot_covers_all_monitored_instrument_types(self):
        self.assertEqual(
            set(self.registry.snapshot()),
            {"psu", "dmm", "oscilloscope", "audio_analyzer", "istj"},
        )

    def test_listener_pause_waits_for_in_flight_poll_and_blocks_new_polls(self):
        listener = DeviceListener(DeviceType.PSU)
        self.assertTrue(listener._begin_poll())

        self.assertFalse(listener.pause(timeout=0.01))
        listener._end_poll()
        self.assertTrue(listener.pause(timeout=0.01))
        self.assertFalse(listener._begin_poll())

        listener.resume()
        self.assertTrue(listener._begin_poll())
        listener._end_poll()

    def test_worker_session_publication_marks_same_invalid_handle_disconnected(self):
        class InvalidSession(RuntimeError):
            pass

        class ClosedVisaHandle:
            @property
            def resource_name(self):
                raise InvalidSession("Invalid session handle. The resource might be closed.")

        handle = ClosedVisaHandle()
        resource_manager = object()
        session = self.registry.publish(
            "dmm", handle, resource_name="USB::RIGOL::DM3068",
            identity="RIGOL,DM3068", resource_manager=resource_manager,
            resource_manager_owner="ConnectionWorker VISA scan",
        )
        monitor = DeviceMonitor(registry=self.registry)
        worker = SimpleNamespace(
            psu_inst=None,
            dmm_connection=handle,
            oscilloscope_connection=None,
            resource_managers={"shared_scan": resource_manager},
        )

        monitor.publish_worker_sessions(worker)

        updated = self.registry.get("dmm")
        self.assertFalse(updated.connected)
        self.assertIsNone(updated.handle)
        self.assertGreater(updated.generation, session.generation)
        self.assertIsNone(worker.dmm_connection)
        self.assertIn("dmm", monitor._last_invalid_worker_sessions)

    def test_valid_registry_replacement_replaces_stale_worker_reference(self):
        class BrokenVisaHandle:
            @property
            def resource_name(self):
                raise AssertionError("stale candidate must not be dereferenced")

        old_handle = BrokenVisaHandle()
        new_handle = MagicMock()
        current = self.registry.publish(
            "dmm", new_handle, resource_name="USB::RIGOL::DM3068",
            resource_manager=object(),
        )
        monitor = DeviceMonitor(registry=self.registry)
        worker = SimpleNamespace(
            psu_inst=None,
            dmm_connection=old_handle,
            oscilloscope_connection=None,
            resource_managers={"shared_scan": object()},
        )

        with patch("devices.device_monitor.crash_event") as diagnostic:
            monitor.publish_worker_sessions(worker)

        self.assertIs(worker.dmm_connection, new_handle)
        self.assertEqual(self.registry.get("dmm").generation, current.generation)
        adopted = next(
            call for call in diagnostic.call_args_list
            if call.args and call.args[0] == "WORKER_STALE_SESSION_REPLACED_BY_REGISTRY"
        )
        self.assertEqual(adopted.kwargs["resource_key"], "dmm")
        self.assertEqual(adopted.kwargs["resource_generation"], current.generation)

    def test_psu_disconnect_through_monitor_clears_connection_worker_owner(self):
        from workers.connection_worker import ConnectionWorker

        handle = MagicMock()
        handle.resource_name = "USB::RIGOL::DP832"
        manager = object()
        session = self.registry.publish(
            "psu", handle, resource_name=handle.resource_name,
            identity="RIGOL,DP832", resource_manager=manager,
            resource_manager_owner="devices.power_supply",
        )
        worker = ConnectionWorker(self.registry)
        worker.resource_managers["psu"] = manager
        worker.publish_psu_session(handle, "test", resource_name=handle.resource_name,
                                   identity="RIGOL,DP832", resource_manager=manager)
        monitor = DeviceMonitor(registry=self.registry)
        monitor._worker = worker

        retired = monitor.mark_psu_session_disconnected(
            "test disconnect", expected_generation=session.generation,
        )

        self.assertFalse(retired.connected)
        self.assertIsNone(worker.psu_inst)
        self.assertFalse(worker.psu_session_valid)
        self.assertEqual(worker.psu_session_generation, retired.generation)
        self.assertFalse(self.registry.get("psu").connected)
        self.assertIsNone(self.registry.get("psu").handle)

    def test_stale_psu_disconnect_cannot_clear_newer_publication(self):
        old = MagicMock()
        old.resource_name = "USB::OLD"
        initial = self.registry.publish("psu", old, resource_name="USB::OLD")
        monitor = DeviceMonitor(registry=self.registry)
        winner = MagicMock()
        winner.resource_name = "USB::NEW"
        current = monitor.publish_psu_session(
            winner, resource_manager=object(), identity="RIGOL,DP832",
            expected_generation=initial.generation,
        )
        self.assertIsNotNone(current)

        retired = monitor.mark_psu_session_disconnected(
            "late stale disconnect", expected_generation=initial.generation,
        )

        self.assertIsNone(retired)
        self.assertTrue(self.registry.get("psu").connected)
        self.assertIs(self.registry.get("psu").handle, winner)

    def test_worker_reconciliation_rejects_retired_psu_handle(self):
        from workers.connection_worker import ConnectionWorker

        class RetiredHandle:
            @property
            def resource_name(self):
                raise AssertionError("retired VISA metadata must not be queried")

        old = RetiredHandle()
        session = self.registry.publish("psu", old, resource_name="USB::OLD::PSU")
        monitor = DeviceMonitor(registry=self.registry)
        worker = ConnectionWorker(self.registry)
        worker.psu_inst = old
        worker.psu_session_valid = True
        monitor._worker = worker
        monitor.mark_psu_session_disconnected(
            "USB removed", expected_generation=session.generation,
        )
        # Simulate the stale compatibility reference found in the crash log.
        worker.psu_inst = old

        monitor.publish_worker_sessions(worker)

        self.assertFalse(self.registry.get("psu").connected)
        self.assertIsNone(self.registry.get("psu").handle)
        self.assertIsNone(worker.psu_inst)
        self.assertFalse(worker.device_status["PSU (Power Supply)"])

    def test_new_psu_handle_can_publish_after_old_handle_was_invalidated(self):
        from workers.connection_worker import ConnectionWorker

        old = MagicMock()
        old.resource_name = "USB::OLD::PSU"
        initial = self.registry.publish("psu", old, resource_name=old.resource_name)
        monitor = DeviceMonitor(registry=self.registry)
        worker = ConnectionWorker(self.registry)
        worker.psu_inst = old
        monitor._worker = worker
        retired = monitor.mark_psu_session_disconnected(
            "USB removed", expected_generation=initial.generation,
        )
        replacement = MagicMock()
        replacement.resource_name = "USB::NEW::PSU"
        worker.psu_inst = replacement
        worker.psu_session_valid = True
        worker.resource_managers["psu"] = object()

        monitor.publish_worker_sessions(worker)

        current = self.registry.get("psu")
        self.assertTrue(current.connected)
        self.assertIs(current.handle, replacement)
        self.assertGreater(current.generation, retired.generation)
        self.assertEqual(worker.psu_session_generation, current.generation)

    def test_equipment_self_test_disconnect_sync_uses_shared_owner_handoff(self):
        from screens.equipment_self_check_screen import SelfTestWorker
        from workers.connection_worker import ConnectionWorker

        handle = MagicMock()
        handle.resource_name = "USB::RIGOL::DP832"
        session = self.registry.publish(
            "psu", handle, resource_name=handle.resource_name,
            identity="RIGOL,DP832", resource_manager=object(),
            resource_manager_owner="devices.power_supply",
        )
        worker_owner = ConnectionWorker(self.registry)
        worker_owner.psu_inst = handle
        worker_owner.psu_session_valid = True
        worker_owner.psu_session_generation = session.generation
        worker_owner.device_status["PSU (Power Supply)"] = True
        monitor = DeviceMonitor(registry=self.registry)
        monitor._worker = worker_owner

        fake = SimpleNamespace(
            instrument_registry=self.registry, _monitor=monitor,
            psu=SimpleNamespace(
                psu_inst=handle, _disconnect_in_progress=True,
                psu_lock=monitor._psu_lock,
                bind_session=MagicMock(),
            ),
            osc_conn=None,
        )
        with patch("core.dmm_reader.sync_run_all_session", return_value=None), \
             patch("devices.apx_analyzer.APX_SESSION_OWNER.snapshot",
                   return_value=SimpleNamespace(valid=False, handle=None)):
            SelfTestWorker._sync_registry_sessions(fake)

        self.assertFalse(self.registry.get("psu").connected)
        self.assertIsNone(self.registry.get("psu").handle)
        self.assertIsNone(worker_owner.psu_inst)
        self.assertFalse(worker_owner.psu_session_valid)
        self.assertIsNone(fake.psu.psu_inst)

    def test_invalid_scope_does_not_block_monitor_pause_for_shutdown(self):
        class InvalidSession(RuntimeError):
            pass

        class ClosedScope:
            @property
            def resource_name(self):
                raise InvalidSession("Invalid session handle")

        registry = InstrumentRegistry()
        scope = ClosedScope()
        registry.publish("oscilloscope", scope, resource_name="USB::TEK")
        monitor = DeviceMonitor(registry=registry)
        worker = SimpleNamespace(
            psu_inst=None, dmm_connection=None, oscilloscope_connection=scope,
            resource_managers={"shared_scan": object()},
            device_status={"Oscilloscope": True},
        )
        monitor._worker = worker
        monitor._invoke_timer_owner = lambda _slot: True

        self.assertTrue(monitor.pause_for_self_test())

        self.assertIn("oscilloscope", monitor._last_invalid_worker_sessions)
        self.assertFalse(registry.get("oscilloscope").connected)
        self.assertIsNone(worker.oscilloscope_connection)
        self.assertFalse(worker.device_status["Oscilloscope"])

    def test_run_all_stops_before_sequence_when_live_scope_validation_fails(self):
        from screens.equipment_self_check_screen import SelfTestWorker

        class InvalidSession(RuntimeError):
            pass

        class ClosedScope:
            @property
            def resource_name(self):
                raise InvalidSession("Invalid session handle")

        registry = InstrumentRegistry()
        scope = ClosedScope()
        registry.publish("oscilloscope", scope, resource_name="USB::TEK")
        monitor = DeviceMonitor(registry=registry)
        connection_worker = SimpleNamespace(
            psu_inst=None, dmm_connection=None, oscilloscope_connection=scope,
            resource_managers={"shared_scan": object()},
            device_status={"Oscilloscope": True},
        )
        monitor._worker = connection_worker
        monitor._invoke_timer_owner = lambda _slot: True
        worker = SelfTestWorker(
            "All Devices", True, ["Oscilloscope"], [], monitor=monitor,
        )
        output = []
        worker.log_signal.connect(lambda message, error: output.append((message, error)))

        with patch("core.relay_hooks.install_relay_hooks"), \
             patch("core.relay_hooks.remove_relay_hooks"), \
             patch("core.equipment_apx_recovery.install_equipment_apx_recovery_hooks"), \
             patch("core.equipment_apx_recovery.remove_equipment_apx_recovery_hooks"), \
             patch.object(worker, "_cleanup_after_test"), \
             patch.object(worker, "_run_all_device_tests") as run_sequence:
            worker.run()

        self.assertFalse(worker._passed)
        self.assertTrue(any("live validation: Oscilloscope" in message for message, _ in output))
        run_sequence.assert_not_called()
        self.assertIn("oscilloscope", monitor._last_invalid_worker_sessions)
        self.assertFalse(registry.get("oscilloscope").connected)
        monitor.resume_after_self_test()


if __name__ == "__main__":
    unittest.main()
