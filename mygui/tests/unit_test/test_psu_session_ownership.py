"""Mock regressions for application-wide PSU session ownership."""

import os
import threading
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import MethodType, SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import main3
from PyQt5.QtCore import QEvent
from PyQt5.QtWidgets import QApplication, QMainWindow, QMessageBox, QWidget
from screens import full_test_screen, single_test_interface
from devices.device_monitor import DeviceMonitor
from devices.instrument_registry import InstrumentRegistry
from workers.connection_worker import ConnectionWorker
from psu.psu_transactions import validate_or_recover_psu_session


class PSUShutdownTests(unittest.TestCase):
    def setUp(self):
        self._rm = MagicMock()
        self._rm.list_resources.return_value = ()
        self._rm_patcher = patch.object(main3.pyvisa, "ResourceManager", return_value=self._rm)
        self._rm_patcher.start()

    def tearDown(self):
        self._rm_patcher.stop()

    def test_startup_psu_transport_loss_keeps_old_session_until_candidate_validates(self):
        registry = InstrumentRegistry()
        owner = ConnectionWorker(instrument_registry=registry)
        manager = MagicMock()
        owner.resource_managers["psu"] = manager
        owner.psu_connection = "USB0::0x1AB1::0x0E11::SERIAL::INSTR"
        owner.psu_identity = "RIGOL TECHNOLOGIES,DP832,SERIAL,1.0"
        old = MagicMock()
        old.resource_name = owner.psu_connection
        old.query.side_effect = OSError("VI_ERROR_IO")
        owner.publish_psu_session(
            old, "test setup", resource_name=owner.psu_connection,
            identity=owner.psu_identity, resource_manager=manager,
        )
        candidate = MagicMock()
        with patch(
            "psu.psu_helpers.open_fresh_dp832_session",
            return_value=(candidate, owner.psu_connection, owner.psu_identity),
        ) as open_candidate:
            recovered = validate_or_recover_psu_session(
                owner, owner.psu_lock, old, resource_manager=manager,
            )

        self.assertIs(recovered, candidate)
        self.assertIs(owner.psu_inst, candidate)
        self.assertIs(owner.previous_psu_inst, old)
        self.assertIs(registry.get("psu").handle, candidate)
        self.assertTrue(registry.get("psu").connected)
        old.close.assert_not_called()
        open_candidate.assert_called_once()
        self.assertTrue(open_candidate.call_args.kwargs["targeted_discovery"])

    def test_failed_startup_psu_recovery_retains_published_handle(self):
        registry = InstrumentRegistry()
        owner = ConnectionWorker(instrument_registry=registry)
        manager = MagicMock()
        owner.resource_managers["psu"] = manager
        owner.psu_connection = "USB0::0x1AB1::0x0E11::SERIAL::INSTR"
        old = MagicMock()
        old.resource_name = owner.psu_connection
        old.query.side_effect = OSError("VI_ERROR_IO")
        owner.publish_psu_session(
            old, "test setup", resource_name=owner.psu_connection,
            resource_manager=manager,
        )
        with patch(
            "psu.psu_helpers.open_fresh_dp832_session",
            side_effect=OSError("USB device not available"),
        ), patch(
            "devices.power_supply.recover_resource_manager", return_value=manager,
        ):
            with self.assertRaisesRegex(RuntimeError, "existing handle was retained"):
                validate_or_recover_psu_session(
                    owner, owner.psu_lock, old, resource_manager=manager,
                )

        self.assertIs(owner.psu_inst, old)
        self.assertIs(registry.get("psu").handle, old)
        self.assertTrue(registry.get("psu").connected)
        old.close.assert_not_called()

    def test_application_exit_recovers_io_failed_handle_before_closing(self):
        registry = InstrumentRegistry()
        owner = ConnectionWorker(instrument_registry=registry)
        manager = MagicMock()
        owner.resource_managers["psu"] = manager
        owner.psu_connection = "USB0::0x1AB1::0x0E11::SERIAL::INSTR"
        owner.psu_identity = "RIGOL TECHNOLOGIES,DP832,SERIAL,1.0"
        old = MagicMock()
        old.resource_name = owner.psu_connection
        old.query.side_effect = OSError("VI_ERROR_IO")
        owner.publish_psu_session(
            old, "test setup", resource_name=owner.psu_connection,
            identity=owner.psu_identity, resource_manager=manager,
        )
        candidate = MagicMock()
        candidate.resource_name = owner.psu_connection
        candidate.query.side_effect = [
            "RIGOL TECHNOLOGIES,DP832,SERIAL,1.0", "OFF", "OFF", "OFF",
        ]
        worker = main3.PSUShutdownThread(old, owner.psu_lock, owner=owner, purpose="exit")
        with patch(
            "psu.psu_helpers.open_fresh_dp832_session",
            return_value=(candidate, owner.psu_connection, owner.psu_identity),
        ) as open_candidate:
            recovered, detail = worker._recover_and_verify_exit_shutdown(
                old, owner.psu_lock,
            )

        self.assertTrue(recovered, detail)
        self.assertIs(owner.psu_inst, candidate)
        self.assertIs(owner.previous_psu_inst, old)
        self.assertIs(registry.get("psu").handle, candidate)
        self.assertEqual(candidate.write.call_args_list, [
            unittest.mock.call("OUTP CH1,OFF"), unittest.mock.call("OUTP CH2,OFF"),
            unittest.mock.call("OUTP CH3,OFF"),
        ])
        self.assertEqual(candidate.query.call_args_list, [
            unittest.mock.call("*IDN?"), unittest.mock.call("OUTP? CH1"),
            unittest.mock.call("OUTP? CH2"), unittest.mock.call("OUTP? CH3"),
        ])
        old.close.assert_not_called()
        open_candidate.assert_called_once()

    def _handle(self, states=("OFF", "OFF", "OFF")):
        handle = MagicMock()
        handle.query.side_effect = ["RIGOL TECHNOLOGIES,DP832,TEST,1.0", *states[:2], states[2]]
        return handle

    def test_disconnect_shutdown_touches_and_verifies_only_ch3_without_discovery(self):
        handle = MagicMock()
        handle.query.side_effect = ["RIGOL TECHNOLOGIES,DP832,TEST,1.0", "OFF"]
        lock = threading.RLock()
        with patch.object(main3.pyvisa, "ResourceManager", side_effect=AssertionError("unexpected manager")), \
             patch.object(main3.time, "sleep") as sleep:
            self.assertTrue(main3.shutdown_psu_ch3(handle, lock))

        sleep.assert_not_called()
        self.assertEqual(handle.write.call_args_list, [unittest.mock.call("OUTP CH3,OFF")])
        self.assertEqual(handle.query.call_args_list, [
            unittest.mock.call("*IDN?"), unittest.mock.call("OUTP? CH3"),
        ])

    def test_disconnect_shutdown_fails_when_ch3_readback_is_not_off(self):
        handle = MagicMock()
        handle.query.side_effect = ["RIGOL TECHNOLOGIES,DP832,TEST,1.0", "ON"]
        self.assertFalse(main3.shutdown_psu_ch3(handle, threading.RLock()))
        self.assertEqual(handle.write.call_args_list, [unittest.mock.call("OUTP CH3,OFF")])

    def test_application_shutdown_targets_each_channel_explicitly(self):
        handle = self._handle()
        self.assertTrue(main3.shutdown_psu_all_channels(handle, threading.RLock()))
        self.assertEqual(handle.write.call_args_list, [
            unittest.mock.call("OUTP CH1,OFF"), unittest.mock.call("OUTP CH2,OFF"),
            unittest.mock.call("OUTP CH3,OFF"),
        ])
        self.assertEqual(handle.query.call_args_list, [
            unittest.mock.call("*IDN?"), unittest.mock.call("OUTP? CH1"),
            unittest.mock.call("OUTP? CH2"), unittest.mock.call("OUTP? CH3"),
        ])

    def test_application_shutdown_keeps_each_write_and_readback_in_one_lock(self):
        events = []
        class TrackingLock:
            def __enter__(self):
                events.append("LOCK")
                return self
            def __exit__(self, *_args):
                events.append("UNLOCK")
        handle = MagicMock()
        handle.write.side_effect = lambda command: events.append(command)
        handle.query.side_effect = lambda command: events.append(command) or (
            "RIGOL TECHNOLOGIES,DP832,TEST,1.0" if command == "*IDN?" else "OFF"
        )

        self.assertTrue(main3.shutdown_psu_all_channels(handle, TrackingLock()))
        self.assertEqual(events, [
            "LOCK", "*IDN?", "OUTP CH1,OFF", "OUTP? CH1",
            "OUTP CH2,OFF", "OUTP? CH2", "OUTP CH3,OFF", "OUTP? CH3", "UNLOCK",
        ])

    def test_shutdown_holds_one_lock_across_explicitly_verified_sweep(self):
        events = []

        class TrackingLock:
            locked = False
            def acquire(self, timeout=None):
                self.locked = True
                events.append("LOCK")
                return True
            def release(self):
                events.append("UNLOCK")
                self.locked = False
            def __enter__(self):
                self.acquire()
                return self
            def __exit__(self, *_args):
                self.release()

        lock = TrackingLock()
        handle = MagicMock()
        handle.write.side_effect = lambda command: events.append(command)
        handle.query.side_effect = lambda command: events.append(command) or "OFF"

        handle.query.side_effect = lambda command: events.append(command) or (
            "RIGOL TECHNOLOGIES,DP832,TEST,1.0" if command == "*IDN?" else "OFF"
        )

        output = StringIO()
        with redirect_stdout(output):
            self.assertTrue(main3.shutdown_psu_ch3(handle, lock))

        self.assertEqual(events, ["LOCK", "*IDN?", "OUTP CH3,OFF", "OUTP? CH3", "UNLOCK"])
        self.assertIn("CH3-only shutdown verified", output.getvalue())

    def test_application_trigger_uses_connection_owner_handle_and_lock(self):
        app = main3.HALApplication.__new__(main3.HALApplication)
        owner = SimpleNamespace(psu_inst=object(), psu_lock=object())
        app._connection_screen = SimpleNamespace(worker=owner)
        app._active_monitor = None
        app._self_test_refresh_thread = None
        app.current_screen = None
        app._psu_shutdown_done = False
        app._shutdown_in_progress = False
        app._application_exit_requested = False
        app._shutdown_target = None
        app._shutdown_diagnostic = ""
        seen = []

        class Shutdown:
            class Signal:
                def connect(self, callback):
                    self.callback = callback
                def emit(self, *args):
                    self.callback(*args)
            def __init__(self, psu, lock, monitor, screen, owner, coordinator_workers=(), purpose="exit"):
                seen.append((psu, lock, monitor, screen))
                self.success = True
                self.finished = self.Signal()
            def start(self):
                pass

        with patch.object(main3, "PSUShutdownThread", Shutdown), patch.object(main3, "close_apx") as close_apx, \
             patch.object(main3.QApplication, "quit") as app_quit, \
             patch.object(main3.pyvisa, "ResourceManager", side_effect=AssertionError("unexpected manager")):
            self.assertTrue(app._trigger_psu_shutdown())
            self.assertFalse(app._trigger_psu_shutdown())

        self.assertIs(seen[0][0], owner.psu_inst)
        self.assertIs(seen[0][1], owner.psu_lock)
        self.assertFalse(app._psu_shutdown_done)
        self.assertTrue(app._shutdown_in_progress)
        close_apx.assert_not_called()
        app_quit.assert_not_called()

    def test_fresh_dp832_helper_opens_new_session_and_validates_identity(self):
        from psu.psu_helpers import open_fresh_dp832_session

        old = MagicMock()
        fresh = MagicMock()
        fresh.resource_name = "USB0::0x1AB1::0x0E11::DP832123::INSTR"
        fresh.query.return_value = "RIGOL TECHNOLOGIES,DP832,DP832123,1.0"
        manager = MagicMock()
        manager.list_resources.return_value = (fresh.resource_name,)
        manager.open_resource.return_value = fresh
        lock = threading.RLock()

        session, resource, identity = open_fresh_dp832_session(
            manager, lock, preferred_resource=fresh.resource_name,
            expected_identity="RIGOL TECHNOLOGIES,DP832,DP832123,0.0",
        )

        self.assertIs(session, fresh)
        self.assertIsNot(session, old)
        self.assertEqual(resource, fresh.resource_name)
        self.assertEqual(identity, fresh.query.return_value)
        manager.open_resource.assert_called_once_with(fresh.resource_name, timeout=3000)
        fresh.query.assert_called_once_with("*IDN?")

    def test_fresh_dp832_helper_tries_saved_address_before_empty_visa_scan(self):
        from psu.psu_helpers import open_fresh_dp832_session

        address = "USB0::0x1AB1::0x0E11::DP8C274003617::INSTR"
        candidate = MagicMock()
        candidate.query.return_value = "RIGOL TECHNOLOGIES,DP832,DP8C274003617,1.0"
        manager = MagicMock()
        manager.list_resources.return_value = ()
        manager.open_resource.return_value = candidate

        session, resource, identity = open_fresh_dp832_session(
            manager, threading.RLock(), preferred_resource=address,
            expected_identity="RIGOL TECHNOLOGIES,DP832,DP8C274003617,1.0",
            targeted_discovery=True,
        )

        self.assertIs(session, candidate)
        self.assertEqual(resource, address)
        self.assertEqual(identity, candidate.query.return_value)
        manager.open_resource.assert_called_once_with(address, timeout=3000)
        manager.list_resources.assert_not_called()

    def test_fresh_dp832_helper_rejects_identity_mismatch_and_closes_candidate(self):
        from psu.psu_helpers import open_fresh_dp832_session

        candidate = MagicMock()
        candidate.resource_name = "USB0::0x1AB1::0x0E11::OTHER::INSTR"
        candidate.query.return_value = "OTHER,DP832,123,1.0"
        manager = MagicMock()
        manager.list_resources.return_value = (candidate.resource_name,)
        manager.open_resource.return_value = candidate

        with self.assertRaisesRegex(RuntimeError, "Could not establish a fresh Rigol DP832"):
            open_fresh_dp832_session(manager, threading.RLock())
        candidate.close.assert_called_once_with()

    def test_fresh_dp832_helper_reports_discovery_failure(self):
        from psu.psu_helpers import open_fresh_dp832_session

        manager = MagicMock()
        manager.list_resources.return_value = ()
        with self.assertRaisesRegex(RuntimeError, "no candidate DP832"):
            open_fresh_dp832_session(manager, threading.RLock())

    def test_fresh_dp832_helper_recovers_same_serial_at_changed_address(self):
        from psu.psu_helpers import open_fresh_dp832_session

        new_address = "USB0::0x1AB1::0x0E11::SERIAL42::INSTR"
        candidate = MagicMock()
        candidate.query.return_value = "RIGOL TECHNOLOGIES,DP832,SERIAL42,1.0"
        manager = MagicMock()
        manager.list_resources.return_value = (new_address,)
        manager.open_resource.side_effect = [OSError("saved address is no longer present"), candidate]

        session, resource, _identity = open_fresh_dp832_session(
            manager, threading.RLock(),
            preferred_resource="USB0::0x1AB1::0x0E11::OLDADDR::INSTR",
            expected_identity="RIGOL TECHNOLOGIES,DP832,SERIAL42,1.0",
        )
        self.assertIs(session, candidate)
        self.assertEqual(resource, new_address)
        self.assertEqual(manager.open_resource.call_args_list, [
            unittest.mock.call("USB0::0x1AB1::0x0E11::OLDADDR::INSTR", timeout=3000),
            unittest.mock.call(new_address, timeout=3000),
        ])

    def test_fresh_dp832_helper_skips_wrong_instrument_at_saved_address(self):
        from psu.psu_helpers import open_fresh_dp832_session

        saved = "USB0::0x1AB1::0x0E11::OLD::INSTR"
        moved = "USB1::0x1AB1::0x0E11::SERIAL42::INSTR"
        wrong, correct = MagicMock(), MagicMock()
        wrong.query.return_value = "RIGOL TECHNOLOGIES,DP821,OTHER,1.0"
        correct.query.return_value = "RIGOL TECHNOLOGIES,DP832,SERIAL42,1.0"
        manager = MagicMock()
        manager.list_resources.return_value = (saved, moved)
        manager.open_resource.side_effect = [wrong, correct]

        session, resource, _identity = open_fresh_dp832_session(
            manager, threading.RLock(), preferred_resource=saved,
            expected_identity="RIGOL TECHNOLOGIES,DP832,SERIAL42,1.0",
        )
        self.assertIs(session, correct)
        self.assertEqual(resource, moved)
        self.assertEqual(manager.open_resource.call_args_list, [
            unittest.mock.call(saved, timeout=3000),
            unittest.mock.call(moved, timeout=3000),
        ])
        wrong.close.assert_called_once_with()

    def test_fresh_dp832_helper_rejects_ambiguous_matches(self):
        from psu.psu_helpers import open_fresh_dp832_session

        resources = [
            "USB0::0x1AB1::0x0E11::A::INSTR",
            "USB0::0x1AB1::0x0E11::B::INSTR",
        ]
        candidates = [MagicMock(), MagicMock()]
        for candidate in candidates:
            candidate.query.return_value = "RIGOL TECHNOLOGIES,DP832,DIFFERENT,1.0"
        manager = MagicMock()
        manager.list_resources.return_value = resources
        manager.open_resource.side_effect = candidates
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            open_fresh_dp832_session(manager, threading.RLock())
        for candidate in candidates:
            candidate.close.assert_called_once_with()

    def test_fresh_dp832_helper_closes_session_when_idn_query_fails(self):
        from psu.psu_helpers import open_fresh_dp832_session

        address = "USB0::0x1AB1::0x0E11::BROKEN::INSTR"
        candidate = MagicMock()
        candidate.query.side_effect = OSError("IDN timeout")
        manager = MagicMock()
        manager.list_resources.return_value = (address,)
        manager.open_resource.return_value = candidate
        with self.assertRaisesRegex(RuntimeError, "IDN timeout"):
            open_fresh_dp832_session(manager, threading.RLock())
        candidate.close.assert_called_once_with()

    def test_shutdown_resolver_reuses_published_session_without_discovery(self):
        current = MagicMock()
        owner = SimpleNamespace(
            psu_inst=current, psu_lock=threading.RLock(),
            resource_managers={"psu": MagicMock()},
        )
        worker = main3.PSUShutdownThread(current, owner.psu_lock, owner=owner)
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("shutdown must not create a manager")), \
             patch("psu.psu_helpers.open_fresh_dp832_session",
                   side_effect=AssertionError("shutdown must not scan VISA resources")):
            result, lock, error = worker._resolve_psu_session()
        self.assertIs(result, current)
        self.assertIs(lock, owner.psu_lock)
        self.assertEqual(error, "")

    def test_shutdown_resolver_accepts_same_live_handle_after_registry_republishes(self):
        registry = InstrumentRegistry()
        handle = MagicMock()
        registry.publish("psu", handle, resource_name="USB::PSU")
        owner = SimpleNamespace(
            psu_inst=handle, psu_lock=threading.RLock(),
            psu_session_generation=1, resource_managers={"psu": MagicMock()},
        )
        registry.mark_disconnected("psu", "monitor refresh", clear_handle=True)
        registry.publish("psu", handle, resource_name="USB::PSU")
        monitor = SimpleNamespace(registry=registry)
        worker = main3.PSUShutdownThread(
            handle, owner.psu_lock, owner=owner, monitor=monitor,
        )

        session, lock, error = worker._resolve_psu_session()

        self.assertIs(session, handle)
        self.assertIs(lock, owner.psu_lock)
        self.assertEqual(error, "")
        self.assertNotEqual(owner.psu_session_generation, registry.get("psu").generation)

    def test_shutdown_resolver_reports_missing_published_session_as_unknown(self):
        owner = SimpleNamespace(
            psu_inst=None, psu_lock=threading.RLock(),
            resource_managers={"psu": MagicMock()},
        )
        worker = main3.PSUShutdownThread(None, owner.psu_lock, owner=owner)
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("no fallback session")), \
             patch("psu.psu_helpers.open_fresh_dp832_session",
                   side_effect=AssertionError("no resource scan")):
            session, _lock, error = worker._resolve_psu_session()
        self.assertIsNone(session)
        self.assertIn("UNKNOWN", error)
        self.assertIsNone(owner.psu_inst)

    def test_shutdown_resolver_rejects_owner_handle_when_registry_is_disconnected(self):
        from devices.device_monitor import DeviceMonitor
        from devices.instrument_registry import InstrumentRegistry

        class InvalidSessionHandle:
            @property
            def resource_name(self):
                raise AssertionError("stale VISA metadata must not be read")

        handle = InvalidSessionHandle()
        owner = SimpleNamespace(
            psu_inst=handle, psu_lock=threading.RLock(),
            psu_session_generation=2, psu_connection="USB::PSU",
        )
        registry = InstrumentRegistry()
        registry.mark_disconnected("psu", "recovery failed", clear_handle=True)
        monitor = DeviceMonitor(registry=registry)
        worker = main3.PSUShutdownThread(
            handle, owner.psu_lock, owner=owner, monitor=monitor,
        )

        resolved, _lock, error = worker._resolve_psu_session()

        self.assertIsNone(resolved)
        self.assertIn("UNKNOWN", error)
        self.assertIsNone(worker.psu)

    def test_successful_shutdown_clears_closed_manager_from_monitor_references(self):
        from devices.instrument_registry import InstrumentRegistry

        owner = SimpleNamespace(
            psu_inst=MagicMock(), psu_lock=threading.RLock(),
            psu_connection="USB0::0x1AB1::0x0E11::SERIAL::INSTR",
            resource_managers={"psu": MagicMock()},
        )
        monitor_worker = SimpleNamespace(
            psu_inst=MagicMock(),
            resource_managers={"psu": self._rm},
            device_status={"PSU (Power Supply)": True},
        )
        registry = InstrumentRegistry()
        handle = MagicMock()
        registry.publish("psu", handle, resource_manager=self._rm)
        monitor = SimpleNamespace(registry=registry, _worker=monitor_worker)
        worker = main3.PSUShutdownThread(None, owner.psu_lock, owner=owner, monitor=monitor)

        worker._clear_monitor_psu_reference()

        session = registry.get("psu")
        self.assertIsNone(session.handle)
        self.assertIsNone(session.resource_manager)
        self.assertIsNone(monitor_worker.psu_inst)
        self.assertIsNone(monitor_worker.resource_managers["psu"])

    def test_shutdown_resolver_does_not_create_or_close_managers(self):
        owner = SimpleNamespace(
            psu_inst=MagicMock(), psu_lock=threading.RLock(),
            resource_managers={"psu": MagicMock()},
        )
        worker = main3.PSUShutdownThread(owner.psu_inst, owner.psu_lock, owner=owner)
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("no new ResourceManager")), \
             patch("psu.psu_helpers.open_fresh_dp832_session",
                   side_effect=AssertionError("no resource scan")):
            session, _lock, error = worker._resolve_psu_session()
        self.assertIs(session, owner.psu_inst)
        self.assertEqual(error, "")
        self.assertNotIn("_psu_shutdown_owned_rm", owner.__dict__)

    def test_application_owner_is_available_without_a_current_test_screen(self):
        app = main3.HALApplication.__new__(main3.HALApplication)
        owner = SimpleNamespace(psu_inst=object(), psu_lock=object())
        app._psu_owner = owner
        app.current_screen = None
        self.assertIs(app._get_psu_owner(), owner)

    def test_current_connection_worker_replaces_stale_cached_shutdown_owner(self):
        app = main3.HALApplication.__new__(main3.HALApplication)
        stale = SimpleNamespace(psu_inst=None, psu_lock=threading.RLock())
        current_handle = object()
        current_lock = threading.RLock()
        current = SimpleNamespace(psu_inst=current_handle, psu_lock=current_lock)
        app._psu_owner = stale
        app._connection_screen = SimpleNamespace(worker=current)

        self.assertIs(app._get_psu_owner(), current)


class ApplicationExitCoordinatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._rm = MagicMock()
        self._rm.list_resources.return_value = ()
        self._rm_patcher = patch.object(main3.pyvisa, "ResourceManager", return_value=self._rm)
        self._rm_patcher.start()

    def tearDown(self):
        self._rm_patcher.stop()

    def _app(self):
        app = main3.HALApplication.__new__(main3.HALApplication)
        app._psu_shutdown_done = False
        app._shutdown_in_progress = False
        app._application_exit_requested = False
        app._shutdown_target = None
        app._shutdown_diagnostic = ""
        app._shutdown_thread = None
        app.current_screen = None
        app.main_window = None
        app._connection_screen = None
        app._active_monitor = None
        app._navigation_screens = set()
        app._navigation_in_progress = False
        app._test_selection_screen = None
        return app

    def test_close_event_is_ignored_and_starts_shutdown_without_wait(self):
        app = self._app()
        target = object()
        app.current_screen = target

        class CloseEvent:
            def type(self):
                return QEvent.Close
            def ignore(self):
                self.ignored = True
            def spontaneous(self):
                return True

        event = CloseEvent()
        with patch.object(app, "_begin_application_shutdown",
                          side_effect=lambda: self.assertTrue(app._application_exit_requested)) as begin:
            self.assertTrue(app.eventFilter(target, event))
        self.assertTrue(event.ignored)
        self.assertTrue(app._application_exit_requested)
        self.assertIs(app._shutdown_target, target)
        begin.assert_called_once_with()

    def test_main_window_close_sets_exit_flag_before_shutdown(self):
        app = self._app()
        target = QMainWindow()
        app.main_window = target

        class CloseEvent:
            def type(self):
                return QEvent.Close
            def ignore(self):
                self.ignored = True

        event = CloseEvent()
        with patch.object(app, "_begin_application_shutdown",
                          side_effect=lambda: self.assertTrue(app._application_exit_requested)) as begin:
            self.assertTrue(app.eventFilter(target, event))
        self.assertTrue(event.ignored)
        self.assertIs(app._shutdown_target, target)
        begin.assert_called_once_with()

    def test_repeated_close_during_shutdown_does_not_start_duplicate_coordinator(self):
        app = self._app()
        target = QMainWindow()
        app.current_screen = target

        class CloseEvent:
            def type(self):
                return QEvent.Close
            def ignore(self):
                self.ignored = True
            def spontaneous(self):
                return True

        with patch.object(app, "_begin_application_shutdown") as begin:
            self.assertTrue(app.eventFilter(target, CloseEvent()))
            self.assertTrue(app.eventFilter(target, CloseEvent()))
        self.assertTrue(app._application_exit_requested)
        begin.assert_called_once_with()

    def test_programmatic_screen_close_does_not_start_application_shutdown(self):
        app = self._app()
        target = QMainWindow()
        app.current_screen = target

        class CloseEvent:
            def type(self):
                return QEvent.Close
            def spontaneous(self):
                return False

        with patch.object(QApplication, "eventFilter", return_value=False), \
             patch.object(app, "_begin_application_shutdown") as begin:
            self.assertFalse(app.eventFilter(target, CloseEvent()))
        begin.assert_not_called()

    def test_showing_child_widget_does_not_replace_active_screen(self):
        app = self._app()
        active = QMainWindow()
        child = QWidget()
        app.current_screen = active

        class ShowEvent:
            def type(self):
                return QEvent.Show

        with patch.object(QApplication, "eventFilter", return_value=False):
            self.assertFalse(app.eventFilter(child, ShowEvent()))
        self.assertIs(app.current_screen, active)

    def test_showing_application_window_does_not_steal_navigation_ownership(self):
        app = self._app()
        screen = QMainWindow()
        active = QMainWindow()
        app.current_screen = active

        class ShowEvent:
            def type(self):
                return QEvent.Show

        self.assertFalse(app.eventFilter(screen, ShowEvent()))
        self.assertIs(app.current_screen, active)
        self.assertIn(screen, app._navigation_screens)

    def test_spontaneous_close_of_registered_reports_window_starts_psu_shutdown(self):
        app = self._app()
        active = QMainWindow()
        reports = QMainWindow()
        app.current_screen = active
        app._navigation_screens.add(reports)

        class CloseEvent:
            def type(self):
                return QEvent.Close
            def ignore(self):
                self.ignored = True
            def spontaneous(self):
                return True

        event = CloseEvent()
        with patch.object(app, "_begin_application_shutdown") as begin:
            self.assertTrue(app.eventFilter(reports, event))
        self.assertTrue(event.ignored)
        self.assertTrue(app._application_exit_requested)
        self.assertIs(app._shutdown_target, reports)
        begin.assert_called_once_with()

    def test_explicit_quit_uses_same_coordinator(self):
        app = self._app()
        with patch.object(app, "_begin_application_shutdown",
                          side_effect=lambda: self.assertTrue(app._application_exit_requested)) as begin:
            app.quit()
        begin.assert_called_once_with()
        self.assertTrue(app._application_exit_requested)

    def test_exit_request_blocks_queued_navigation_and_test_selection_creation(self):
        app = self._app()
        app._application_exit_requested = True
        selection = MagicMock()
        app._test_selection_screen = selection
        source = MagicMock()
        destination = MagicMock()

        self.assertFalse(app._navigate_screen(source, destination))
        self.assertFalse(app.show_test_selection(source_screen=source))
        self.assertIsNone(app._on_equipment_self_check_return(source))
        destination.show.assert_not_called()
        selection.show.assert_not_called()
        selection.set_hardware_coordination_locked.assert_not_called()

    def test_exit_coordination_failure_does_not_block_application_close(self):
        app = self._app()
        app._application_exit_requested = True
        target = MagicMock()
        app._shutdown_target = target

        with patch.object(QMessageBox, "critical") as critical:
            app._on_psu_shutdown_completed(False, "worker did not stop")

        self.assertTrue(app._application_exit_requested)
        self.assertTrue(app._psu_shutdown_done)
        target.close.assert_called_once_with()
        critical.assert_not_called()

    def test_application_exit_attempts_all_channels_without_output_queries(self):
        handle = MagicMock()
        handle.resource_name = "USB0::0x1AB1::0x0E11::TEST::INSTR"
        handle.query.side_effect = AssertionError("application close must not query output state")
        manager = MagicMock()
        owner = SimpleNamespace(psu_inst=handle, device_status={"PSU (Power Supply)": True},
                                psu_lock=threading.RLock(), psu_connection=handle.resource_name,
                                psu_identity="RIGOL TECHNOLOGIES,DP832,TEST,1.0",
                                resource_managers={"psu": manager})
        worker = main3.PSUShutdownThread(handle, owner.psu_lock, owner=owner)
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("shutdown must not create a manager")):
            worker.run()

        self.assertTrue(worker.success)
        self.assertFalse(worker.verified_off)
        handle.query.assert_not_called()
        self.assertEqual(handle.write.call_args_list, [
            unittest.mock.call(":OUTP CH1,OFF"), unittest.mock.call(":OUTP CH2,OFF"),
            unittest.mock.call(":OUTP CH3,OFF"),
        ])
        handle.close.assert_not_called()
        self.assertIs(owner.psu_inst, handle)
        self.assertFalse(owner._psu_shutdown_verified_off)
        self.assertTrue(owner.device_status["PSU (Power Supply)"])

    def test_shutdown_quiesces_after_invalid_scope_without_blocking_psu_verification(self):
        class InvalidSession(RuntimeError):
            pass

        class ClosedScope:
            @property
            def resource_name(self):
                raise InvalidSession("Invalid session handle")

        registry = InstrumentRegistry()
        psu = MagicMock()
        psu.resource_name = "USB::RIGOL::DP832"
        psu.query.side_effect = AssertionError("simulated transport failure")
        scope = ClosedScope()
        registry.publish("psu", psu, resource_name=psu.resource_name)
        registry.publish("oscilloscope", scope, resource_name="USB::TEK")
        owner = SimpleNamespace(
            psu_inst=psu, psu_lock=threading.RLock(),
            resource_managers={"psu": MagicMock(), "shared_scan": MagicMock()},
            device_status={"PSU (Power Supply)": True, "Oscilloscope": True},
            psu_connection=psu.resource_name, psu_identity="RIGOL,DP832,TEST,1.0",
        )
        monitor = DeviceMonitor(registry=registry)
        monitor._worker = owner
        monitor._invoke_timer_owner = lambda _slot: True
        worker = main3.PSUShutdownThread(
            psu, owner.psu_lock, monitor=monitor, owner=owner, purpose="exit",
        )

        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("shutdown must not open a competing manager")):
            worker.run()

        self.assertTrue(worker.success)
        self.assertFalse(worker.verified_off)
        writes = [call.args[0] for call in psu.write.call_args_list]
        self.assertTrue(all(f":OUTP CH{channel},OFF" in writes for channel in (1, 2, 3)))
        psu.query.assert_not_called()
        self.assertIn("oscilloscope", monitor._last_invalid_worker_sessions)
        self.assertFalse(registry.get("oscilloscope").connected)
        self.assertIsNone(owner.oscilloscope_connection)

    def test_disconnect_worker_uses_ch3_only_policy_then_retires_after_readback(self):
        events = []
        handle = MagicMock()
        handle.resource_name = "USB::DP832"
        handle.write.side_effect = lambda command: events.append(("write", command))
        handle.query.side_effect = lambda command: events.append(("query", command)) or (
            "RIGOL TECHNOLOGIES,DP832,SERIAL,1.0" if command == "*IDN?" else "OFF"
        )
        handle.close.side_effect = lambda: events.append(("close", None))
        owner = SimpleNamespace(
            psu_inst=handle, psu_lock=threading.RLock(),
            psu_connection=handle.resource_name,
            resource_managers={"psu": MagicMock()},
        )
        worker = main3.PSUShutdownThread(handle, owner.psu_lock, owner=owner, purpose="disconnect")
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("disconnect must not create a VISA manager")):
            worker.run()

        self.assertTrue(worker.success)
        self.assertEqual(events, [
            ("query", "*IDN?"), ("write", "OUTP CH3,OFF"),
            ("query", "OUTP? CH3"), ("close", None),
        ])

    def test_failed_readback_retains_session_and_diagnostic(self):
        handle = MagicMock()
        handle.query.side_effect = ["RIGOL TECHNOLOGIES,DP832,TEST,1.0", "ON", "OFF", "OFF"]
        handle.resource_name = "USB0::0x1AB1::0x0E11::TEST::INSTR"
        owner = SimpleNamespace(psu_inst=handle, psu_lock=threading.RLock(),
                                psu_connection=handle.resource_name,
                                resource_managers={"psu": MagicMock()})
        worker = main3.PSUShutdownThread(handle, owner.psu_lock, owner=owner, purpose="disconnect")
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("no shutdown discovery")):
            worker.run()

        self.assertFalse(worker.success)
        self.assertIn("not verified for CH3", worker.diagnostic)
        self.assertEqual(worker.shutdown_state, "shutdown_failed_unverified")
        handle.close.assert_not_called()
        self.assertIs(owner.psu_inst, handle)
        self.assertFalse(getattr(owner, "_psu_shutdown_verified_off", False))
        self.assertNotIn("_psu_shutdown_owned_rm", owner.__dict__)

    def test_partial_shutdown_keeps_manager_until_retry_verifies_all_channels(self):
        handle = MagicMock()
        handle.resource_name = "USB0::0x1AB1::0x0E11::SERIAL::INSTR"
        handle.query.side_effect = ["RIGOL TECHNOLOGIES,DP832,SERIAL,1.0", "ON", "OFF", "OFF"]
        owner = SimpleNamespace(
            psu_inst=handle, psu_lock=threading.RLock(),
            psu_connection=handle.resource_name,
            resource_managers={"psu": MagicMock()},
        )
        first_worker = main3.PSUShutdownThread(handle, owner.psu_lock, owner=owner,
                                               purpose="disconnect")
        first_worker.run()
        self.assertFalse(first_worker.success)
        self.assertIs(owner.psu_inst, handle)
        handle.query.side_effect = ["RIGOL TECHNOLOGIES,DP832,SERIAL,1.0", "OFF", "OFF", "OFF"]
        retry = main3.PSUShutdownThread(owner.psu_inst, owner.psu_lock, owner=owner,
                                        purpose="disconnect")
        retry.run()
        self.assertTrue(retry.success)
        handle.close.assert_called_once_with()
        self.assertIsNone(owner.psu_inst)

    def test_resource_manager_stays_open_when_shutdown_session_close_fails(self):
        handle = MagicMock()
        handle.resource_name = "USB0::0x1AB1::0x0E11::SERIAL::INSTR"
        handle.query.side_effect = ["RIGOL TECHNOLOGIES,DP832,SERIAL,1.0", "OFF", "OFF", "OFF"]
        handle.close.side_effect = OSError("session still active")
        manager = MagicMock()
        owner = SimpleNamespace(
            psu_inst=handle, psu_lock=threading.RLock(),
            psu_connection=handle.resource_name,
            _psu_shutdown_owned_rm=manager,
            resource_managers={"psu": MagicMock()},
        )
        worker = main3.PSUShutdownThread(handle, owner.psu_lock, owner=owner,
                                         purpose="disconnect")
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("no shutdown discovery")):
            worker.run()

        self.assertFalse(worker.success)
        self.assertIs(owner.psu_inst, handle)
        self.assertIs(owner._psu_shutdown_owned_rm, manager)
        manager.close.assert_not_called()

    def test_failed_old_session_retirement_blocks_shutdown_until_retry(self):
        handle = MagicMock()
        handle.close.side_effect = [OSError("session busy"), None]
        handle.resource_name = "USB0::0x1AB1::0x0E11::SERIAL::INSTR"
        handle.query.side_effect = ["RIGOL TECHNOLOGIES,DP832,SERIAL,1.0", "OFF", "OFF", "OFF"]
        owner = SimpleNamespace(
            psu_inst=handle, psu_lock=threading.RLock(),
            psu_connection=handle.resource_name,
            resource_managers={"psu": MagicMock()},
        )
        initial = main3.PSUShutdownThread(handle, owner.psu_lock, owner=owner,
                                         purpose="disconnect")
        initial.run()
        self.assertFalse(initial.success)
        self.assertIs(owner.psu_inst, handle)
        handle.query.side_effect = ["RIGOL TECHNOLOGIES,DP832,SERIAL,1.0", "OFF", "OFF", "OFF"]
        retry = main3.PSUShutdownThread(handle, owner.psu_lock, owner=owner,
                                        purpose="disconnect")
        retry.run()
        self.assertTrue(retry.success)
        self.assertEqual(handle.close.call_count, 2)
        self.assertIsNone(owner.psu_inst)

    def test_missing_fresh_session_is_unknown_and_never_reported_as_success(self):
        old = None
        manager = MagicMock()
        owner = SimpleNamespace(psu_inst=old, psu_lock=threading.RLock(),
                                resource_managers={"psu": manager},
                                psu_connection="USB0::0x1AB1::0x0E11::TEST::INSTR")
        worker = main3.PSUShutdownThread(None, owner.psu_lock, owner=owner, purpose="disconnect")
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("no fallback session")), \
             patch("devices.apx_analyzer.generator_control") as gen_off, \
             patch("devices.apx_analyzer.close_apx") as apx_close:
            worker.run()
        self.assertFalse(worker.success)
        self.assertFalse(worker.already_disconnected)
        self.assertFalse(worker.verified_off)
        self.assertEqual(worker.shutdown_state, "session_unavailable_unknown")
        self.assertIn("UNKNOWN", worker.diagnostic)
        self.assertIsNone(owner.psu_inst)
        gen_off.assert_not_called()
        apx_close.assert_not_called()

    def test_application_exit_turns_off_verifies_then_closes_apx(self):
        from devices import apx_analyzer

        session = object()
        events = []
        worker = main3.PSUShutdownThread(None, None, purpose="exit")

        def close_apx():
            events.append("APX CLOSE")
            return True

        with patch.object(apx_analyzer, "get_apx", side_effect=[session, None]), \
             patch.object(apx_analyzer, "generator_control",
                          side_effect=lambda _screen, state=None: events.append(("GENERATOR", state)) or False), \
             patch.object(apx_analyzer, "read_generator_state",
                          side_effect=lambda: events.append("READBACK") or False), \
             patch.object(apx_analyzer, "close_apx", side_effect=close_apx):
            worker._shutdown_apx_for_application_exit()

        self.assertEqual(events, [("GENERATOR", "off"), "READBACK", "APX CLOSE"])
        self.assertTrue(worker.apx_shutdown_verified)

    def test_application_shutdown_invokes_apx_cleanup_once(self):
        owner = SimpleNamespace(psu_inst=None, psu_lock=threading.RLock(),
                                _psu_shutdown_verified_off=True,
                                resource_managers={"psu": MagicMock()})
        worker = main3.PSUShutdownThread(None, owner.psu_lock, owner=owner, purpose="exit")
        with patch.object(worker, "_shutdown_apx_for_application_exit") as shutdown_apx:
            worker.run()
        self.assertFalse(worker.verified_off)
        self.assertTrue(worker.success)
        self.assertEqual(worker.shutdown_state, "commands_unavailable_unverified")
        shutdown_apx.assert_called_once()

    def test_previously_disconnected_owner_is_unknown_without_a_published_session(self):
        owner = SimpleNamespace(psu_inst=None, psu_lock=threading.RLock(),
                                _psu_shutdown_verified_off=True,
                                resource_managers={"psu": MagicMock()})
        worker = main3.PSUShutdownThread(None, owner.psu_lock, owner=owner, purpose="disconnect")
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("no fallback session")):
            worker.run()
        self.assertFalse(worker.success)
        self.assertFalse(worker.already_disconnected)
        self.assertFalse(worker.verified_off)
        self.assertEqual(worker.shutdown_state, "session_unavailable_unknown")

    def test_shutdown_uses_published_session_without_replacement_or_scan(self):
        events = []
        current = MagicMock()
        current.resource_name = "USB0::0x1AB1::0x0E11::TEST::INSTR"
        current.write.side_effect = lambda command: events.append(command)
        current.query.side_effect = lambda command: events.append(command) or (
            "RIGOL TECHNOLOGIES,DP832,TEST,1.0" if command == "*IDN?" else "OFF"
        )
        lock = threading.RLock()
        owner = SimpleNamespace(
            psu_inst=current, psu_lock=lock,
            psu_connection=current.resource_name,
            resource_managers={"psu": MagicMock()},
        )
        worker = main3.PSUShutdownThread(current, lock, owner=owner, purpose="disconnect")
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("no shutdown discovery")), \
             patch("psu.psu_helpers.open_fresh_dp832_session",
                   side_effect=AssertionError("no resource scan")):
            worker.run()

        self.assertTrue(worker.success)
        self.assertLess(events.index("*IDN?"), events.index("OUTP CH3,OFF"))
        self.assertEqual(events, ["*IDN?", "OUTP CH3,OFF", "OUTP? CH3"])
        self.assertIsNone(owner.psu_inst)

    def test_shutdown_does_not_use_registered_manager_or_discover_another_session(self):
        old_manager = MagicMock()
        old_manager.list_resources.side_effect = OSError("VISA RM closed")
        current = MagicMock()
        current.query.side_effect = ["RIGOL TECHNOLOGIES,DP832,TEST,1.0", "OFF", "OFF", "OFF"]
        current.resource_name = "USB0::0x1AB1::0x0E11::TEST::INSTR"
        owner = SimpleNamespace(psu_inst=current, psu_lock=threading.RLock(),
                                psu_connection=current.resource_name,
                                resource_managers={"psu": old_manager})
        worker = main3.PSUShutdownThread(current, owner.psu_lock, owner=owner,
                                         purpose="disconnect")
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("no ResourceManager")), \
             patch("psu.psu_helpers.open_fresh_dp832_session",
                   side_effect=AssertionError("no resource scan")):
            worker.run()
        self.assertTrue(worker.success)
        self.assertIs(owner.resource_managers["psu"], old_manager)
        old_manager.list_resources.assert_not_called()

    def test_invalid_output_readback_is_unverified(self):
        handle = MagicMock()
        handle.query.side_effect = ["RIGOL TECHNOLOGIES,DP832,TEST,1.0", "MAYBE"]
        handle.resource_name = "USB0::0x1AB1::0x0E11::TEST::INSTR"
        owner = SimpleNamespace(psu_inst=handle, psu_lock=threading.RLock(),
                                psu_connection=handle.resource_name,
                                resource_managers={"psu": MagicMock()})
        worker = main3.PSUShutdownThread(handle, owner.psu_lock, owner=owner, purpose="disconnect")
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("no shutdown discovery")):
            worker.run()
        self.assertFalse(worker.success)
        self.assertEqual(worker.shutdown_state, "shutdown_failed_unverified")
        self.assertIn("CH3", worker.diagnostic)
        self.assertIs(owner.psu_inst, handle)
        handle.close.assert_not_called()

    def test_application_exit_write_failures_continue_without_readback(self):
        handle = MagicMock()
        handle.query.side_effect = AssertionError("application exit must not query PSU outputs")
        handle.write.side_effect = [OSError("CH1 failed"), None, OSError("CH3 failed")]
        handle.resource_name = "USB0::0x1AB1::0x0E11::TEST::INSTR"
        owner = SimpleNamespace(psu_inst=handle, psu_lock=threading.RLock(),
                                psu_connection=handle.resource_name,
                                resource_managers={"psu": MagicMock()})
        worker = main3.PSUShutdownThread(handle, owner.psu_lock, owner=owner, purpose="exit")
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("no shutdown discovery")):
            worker.run()
        self.assertTrue(worker.success)
        self.assertFalse(worker.verified_off)
        self.assertEqual(worker.shutdown_state, "off_command_write_failed")
        self.assertIn("CH1", worker.diagnostic)
        writes = [call.args[0] for call in handle.write.call_args_list]
        self.assertTrue(all(f":OUTP CH{channel},OFF" in writes for channel in (1, 2, 3)))
        handle.query.assert_not_called()
        self.assertEqual(set(worker.channel_results), {1, 2, 3})
        handle.close.assert_not_called()
        self.assertIs(owner.psu_inst, handle)

    def test_retry_resolves_current_authoritative_owner_session(self):
        current = MagicMock()
        current.resource_name = "USB0::0x1AB1::0x0E11::TEST::INSTR"
        current.query.side_effect = ["RIGOL TECHNOLOGIES,DP832,TEST,1.0", "OFF", "OFF", "OFF"]
        owner = SimpleNamespace(psu_inst=current, psu_lock=threading.RLock(),
                                psu_connection=current.resource_name,
                                resource_managers={"psu": MagicMock()})
        worker = main3.PSUShutdownThread(object(), owner.psu_lock, owner=owner, purpose="disconnect")
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("no shutdown discovery")):
            worker.run()
        self.assertTrue(worker.success)
        self.assertTrue(worker.verified_off)
        current.close.assert_called_once_with()

    def test_application_exit_keeps_apx_open_when_generator_off_is_unverified(self):
        from devices import apx_analyzer

        worker = main3.PSUShutdownThread(None, None, purpose="exit")
        with patch.object(apx_analyzer, "get_apx", return_value=object()), \
             patch.object(apx_analyzer, "generator_control", return_value=False), \
             patch.object(apx_analyzer, "read_generator_state", return_value=True), \
             patch.object(apx_analyzer, "close_apx") as close:
            worker._shutdown_apx_for_application_exit()
        self.assertFalse(worker.apx_shutdown_verified)
        self.assertIn("not verified", worker.apx_shutdown_diagnostic)
        close.assert_not_called()

    def test_exit_write_failure_attempts_channels_once_without_readback(self):
        handle = MagicMock()
        handle.query.side_effect = AssertionError("application close must not query output state")
        handle.write.side_effect = [OSError("CH1 write failed"), None, None]
        owner = SimpleNamespace(
            psu_inst=handle, psu_lock=threading.RLock(),
            psu_connection="USB0::0x1AB1::0x0E11::TEST::INSTR",
            resource_managers={"psu": MagicMock()},
            device_status={"PSU (Power Supply)": True},
        )
        worker = main3.PSUShutdownThread(handle, owner.psu_lock, owner=owner)
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("no shutdown discovery")):
            worker.run()
        self.assertFalse(worker.already_disconnected)
        self.assertTrue(worker.success)
        self.assertFalse(worker.verified_off)
        self.assertIn("CH1", worker.diagnostic)
        self.assertEqual(handle.write.call_args_list, [
            unittest.mock.call(":OUTP CH1,OFF"), unittest.mock.call(":OUTP CH2,OFF"),
            unittest.mock.call(":OUTP CH3,OFF"),
        ])
        handle.query.assert_not_called()
        handle.close.assert_not_called()
        self.assertIs(owner.psu_inst, handle)

    def test_exit_shutdown_uses_published_handle_and_sends_only_off_writes(self):
        old = MagicMock()
        old.resource_name = "USB0::0x1AB1::0x0E11::TEST::INSTR"
        old.query.side_effect = AssertionError("application close must not query output state")
        owner = SimpleNamespace(
            psu_inst=old, psu_lock=threading.RLock(),
            psu_connection=old.resource_name,
            resource_managers={"psu": MagicMock()},
        )
        worker = main3.PSUShutdownThread(old, owner.psu_lock, owner=owner)
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("no shutdown discovery")):
            worker.run()
        self.assertTrue(worker.success)
        self.assertEqual(worker.shutdown_state, "off_commands_sent")
        self.assertFalse(worker.verified_off)
        old.query.assert_not_called()
        self.assertIs(owner.psu_inst, old)
        old.close.assert_not_called()

    def test_success_callback_closes_target_only_after_worker_result(self):
        app = self._app()
        target = MagicMock()
        app._shutdown_target = target
        with patch("main3.close_apx"):
            app._on_psu_shutdown_completed(True, "")
        self.assertTrue(app._psu_shutdown_done)
        self.assertTrue(app._application_exit_requested)
        target.close.assert_called_once_with()
        self.assertTrue(target._safe_to_close)

    def test_application_exit_callback_closes_when_outputs_are_unverified(self):
        app = self._app()
        target = MagicMock()
        app.current_screen = target
        app._shutdown_target = target
        diagnostic = "PSU shutdown failed; CH1 OFF was not verified."
        thread = SimpleNamespace(channel_results={1: {"verified_off": False}})
        app._shutdown_thread = thread

        with patch.object(QMessageBox, "critical") as critical, \
             patch.object(QApplication, "quit") as quit_app:
            app._on_psu_shutdown_completed(False, diagnostic)

        self.assertTrue(app._psu_shutdown_done)
        self.assertTrue(app._application_exit_requested)
        self.assertFalse(app._shutdown_in_progress)
        self.assertIsNone(app._shutdown_target)
        target.close.assert_called_once_with()
        quit_app.assert_called_once_with()
        critical.assert_not_called()

    def test_application_exit_with_unavailable_psu_closes_without_popup(self):
        app = self._app()
        target = MagicMock()
        app._shutdown_target = target
        app._shutdown_thread = SimpleNamespace(
            channel_results={}, verified_off=False,
        )
        with patch.object(QMessageBox, "critical") as critical, \
             patch.object(QApplication, "quit") as quit_app:
            app._on_psu_shutdown_completed(False, "PSU session unavailable")
        target.close.assert_called_once_with()
        quit_app.assert_called_once_with()
        critical.assert_not_called()
        self.assertTrue(app._psu_shutdown_done)

    def test_application_exit_does_not_require_session_close(self):
        handle = MagicMock()
        handle.resource_name = "USB::DP832"
        handle.close.side_effect = OSError("invalid session handle")
        owner = SimpleNamespace(
            psu_inst=handle, psu_lock=threading.RLock(),
            psu_connection=handle.resource_name,
            resource_managers={"psu": MagicMock()},
        )
        worker = main3.PSUShutdownThread(
            handle, owner.psu_lock, owner=owner, purpose="exit",
        )
        with patch.object(worker, "_shutdown_apx_for_application_exit"):
            worker.run()
        self.assertTrue(worker.success)
        self.assertFalse(worker.verified_off)
        self.assertIn("output state was not queried", worker.diagnostic)
        handle.close.assert_not_called()
        self.assertIs(owner.psu_inst, handle)
        handle.query.assert_not_called()

    def test_application_exit_write_failure_does_not_block_apx_cleanup_or_close(self):
        handle = MagicMock()
        handle.query.side_effect = AssertionError("application exit must not query PSU outputs")
        handle.write.side_effect = OSError("write failed")
        handle.resource_name = "USB0::0x1AB1::0x0E11::TEST::INSTR"
        owner = SimpleNamespace(psu_inst=handle, psu_lock=threading.RLock(),
                                psu_connection=handle.resource_name,
                                resource_managers={"psu": MagicMock()})
        worker = main3.PSUShutdownThread(
            handle, owner.psu_lock, owner=owner, purpose="exit"
        )

        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("no shutdown discovery")), \
             patch.object(worker, "_shutdown_apx_for_application_exit") as close_apx:
            worker.run()

        self.assertTrue(worker.success)
        self.assertFalse(worker.verified_off)
        self.assertEqual(len(handle.write.call_args_list), 3)
        self.assertEqual(worker.shutdown_state, "off_command_write_failed")
        handle.query.assert_not_called()
        handle.close.assert_not_called()
        self.assertIs(owner.psu_inst, handle)
        close_apx.assert_called_once_with()

    def test_application_exit_ch2_write_failure_still_attempts_ch3_and_closes(self):
        handle = MagicMock()
        handle.resource_name = "USB::DP832"
        handle.query.side_effect = AssertionError("application exit must not query PSU outputs")
        handle.write.side_effect = [None, OSError("CH2 write failed"), None]
        owner = SimpleNamespace(
            psu_inst=handle, psu_lock=threading.RLock(),
            resource_managers={"psu": MagicMock()},
        )
        worker = main3.PSUShutdownThread(handle, owner.psu_lock, owner=owner, purpose="exit")
        with patch.object(main3.pyvisa, "ResourceManager",
                          side_effect=AssertionError("application exit must not create a manager")):
            worker.run()

        self.assertTrue(worker.success)
        self.assertFalse(worker.verified_off)
        writes = [call.args[0] for call in handle.write.call_args_list]
        self.assertTrue(all(f":OUTP CH{channel},OFF" in writes for channel in (1, 2, 3)))
        handle.query.assert_not_called()
        handle.close.assert_not_called()
        self.assertIs(owner.psu_inst, handle)
        self.assertIn("CH2", worker.diagnostic)


class TestScreenRediscoveryTests(unittest.TestCase):
    def _screen(self, screen_module):
        lock = threading.RLock()
        manager = MagicMock()
        replacement = MagicMock()
        replacement.resource_name = "USB::RIGOL::DP832"
        owner = SimpleNamespace(
            psu_inst=None,
            psu_connection=replacement.resource_name,
            psu_lock=lock,
            resource_managers={"psu": manager},
            publish_psu_session=MagicMock(side_effect=lambda handle, _source: setattr(owner, "psu_inst", handle)),
        )
        old = MagicMock()
        old.write.side_effect = OSError("stale session")
        old.resource_name = replacement.resource_name
        owner.psu_inst = old
        replacement.query.return_value = "OFF"
        screen = SimpleNamespace(
            psu_inst=old, psu_owner=owner, psu_lock=lock,
            _psu_shutdown_lock=threading.Lock(),
            log_signal=SimpleNamespace(emit=MagicMock()),
        )
        from psu.psu_transactions import run_psu_transaction
        screen._psu_transaction = MethodType(
            lambda self, operation: run_psu_transaction(
                self.psu_owner, self.psu_lock, self.psu_inst, operation,
                on_session=lambda handle: setattr(self, "psu_inst", handle),
            ),
            screen,
        )
        def adopt(self, handle):
            self.psu_inst = handle
            owner.publish_psu_session(handle, "screen reconnect")
        screen._adopt_psu_session = MethodType(adopt, screen)
        screen_class = getattr(screen_module, "SingleTestScreen", None) or screen_module.FullTestScreen
        method = screen_class._safe_shutdown_all_psu_channels
        screen._safe_shutdown_all_psu_channels = MethodType(method, screen)
        return screen, owner, manager, replacement

    def test_single_test_shutdown_fallback_uses_owner_manager_and_publishes(self):
        screen, owner, manager, replacement = self._screen(single_test_interface)
        with patch("psu.psu_helpers.find_psu_specific", return_value=replacement) as discover:
            self.assertTrue(screen._safe_shutdown_all_psu_channels("test"))
        discover.assert_called_once_with(replacement.resource_name, rm=manager)
        owner.publish_psu_session.assert_called_with(replacement, "screen reconnect")
        self.assertIs(screen.psu_inst, replacement)
        self.assertEqual(replacement.write.call_args_list, [
            unittest.mock.call("INST:NSEL 1"), unittest.mock.call("OUTP OFF"),
            unittest.mock.call("INST:NSEL 2"), unittest.mock.call("OUTP OFF"),
            unittest.mock.call("INST:NSEL 3"), unittest.mock.call("OUTP OFF"),
        ])
        self.assertEqual(replacement.query.call_args_list, [
            unittest.mock.call("OUTP?"), unittest.mock.call("OUTP?"),
            unittest.mock.call("OUTP?"),
        ])

    def test_single_test_all_channel_shutdown_does_not_claim_off_without_readback(self):
        screen, _owner, _manager, replacement = self._screen(single_test_interface)
        replacement.query.side_effect = ["OFF", "ON", "OFF"]
        with patch("psu.psu_helpers.find_psu_specific", return_value=replacement):
            self.assertFalse(screen._safe_shutdown_all_psu_channels("test"))

    def test_full_test_shutdown_fallback_uses_owner_manager_and_publishes(self):
        screen, owner, manager, replacement = self._screen(full_test_screen)
        with patch("psu.psu_helpers.find_psu_specific", return_value=replacement) as discover:
            self.assertTrue(screen._safe_shutdown_all_psu_channels("test"))
        discover.assert_called_once_with(replacement.resource_name, rm=manager)
        owner.publish_psu_session.assert_called_with(replacement, "screen reconnect")
        self.assertIs(screen.psu_inst, replacement)


class ManagerLifecycleTests(unittest.TestCase):
    def test_connection_worker_reset_preserves_published_psu_for_retry_and_exit(self):
        registry = InstrumentRegistry()
        manager = MagicMock()
        lock = threading.RLock()
        handle = MagicMock()
        handle.resource_name = "USB::RIGOL::DP832"
        registry.publish(
            "psu", handle, resource_name=handle.resource_name,
            identity="RIGOL TECHNOLOGIES,DP832,TEST,1.0",
            resource_manager=manager, io_lock=lock,
        )
        worker = ConnectionWorker(instrument_registry=registry)
        worker.psu_inst = handle
        worker.device_status = {"PSU (Power Supply)": True}
        published = []
        worker.psu_session_changed.connect(lambda session, source: published.append((session, source)))

        with patch("devices.apx_analyzer.close_apx"):
            worker.reset()

        self.assertIs(worker.psu_inst, handle)
        self.assertEqual(published, [])
        handle.close.assert_not_called()
        session = registry.get("psu")
        self.assertTrue(session.connected)
        self.assertIs(session.handle, handle)

        retry_worker = ConnectionWorker(instrument_registry=registry)
        self.assertIs(retry_worker.psu_inst, handle)
        self.assertIs(retry_worker.psu_lock, lock)
        self.assertIs(retry_worker.resource_managers["psu"], manager)

    def test_connection_startup_cancellation_prevents_new_hardware_discovery(self):
        worker = ConnectionWorker()
        worker.request_shutdown()
        with patch("workers.connection_worker.time.sleep"), \
             patch("workers.connection_worker.discover_power_supply") as discover:
            worker.run()
        discover.assert_not_called()

    def test_shutdown_during_psu_discovery_publishes_session_without_enabling_ch3(self):
        registry = InstrumentRegistry()
        worker = ConnectionWorker(instrument_registry=registry)
        handle = MagicMock()
        handle.resource_name = "USB::RIGOL::DP832"
        manager = MagicMock()

        def discover(_log, _claimed):
            worker.request_shutdown()
            return True, handle.resource_name, handle

        with patch("workers.connection_worker.time.sleep"), \
             patch("workers.connection_worker.discover_power_supply", side_effect=discover), \
             patch("devices.power_supply._rm", manager), \
             patch.object(worker, "_initialize_psu_ch3") as enable_ch3:
            worker.run()

        self.assertIs(worker.psu_inst, handle)
        self.assertIs(registry.get("psu").handle, handle)
        enable_ch3.assert_not_called()

    def test_reset_does_not_close_the_shared_resource_manager(self):
        manager = MagicMock()
        with patch("devices.power_supply._rm", manager):
            from devices.power_supply import reset_resource_manager
            self.assertIs(reset_resource_manager(), manager)
        manager.close.assert_not_called()

    def test_self_test_refresh_replacement_keeps_handle_manager_and_lock_paired(self):
        owner = ConnectionWorker()
        owner.device_status = {"PSU (Power Supply)": False}
        owner.resource_managers["psu"] = MagicMock()
        owner.psu_connection = "USB::RIGOL::DP832"
        old = MagicMock()
        old.resource_name = owner.psu_connection
        owner.psu_inst = old
        monitor = DeviceMonitor()
        monitor._remove_dead_listener = MagicMock(return_value=True)
        # The behavior under test is the synchronous session handoff. Prevent
        # real Qt listeners/reconnect timers from continuing beyond this test.
        monitor._start = MagicMock()
        monitor._reconnect_timer.start = MagicMock()
        monitor.start_all(owner)
        replacement = MagicMock()
        replacement.resource_name = owner.psu_connection

        try:
            with patch("psu.psu_helpers.find_psu_specific", return_value=replacement) as discover, \
                 patch("psu.psu_helpers.pyvisa.ResourceManager", side_effect=AssertionError("new manager")):
                result = monitor._rediscover_registered_psu(owner, old)

            discover.assert_called_once_with(owner.psu_connection, rm=owner.resource_managers["psu"])
            self.assertIs(result, replacement)
            self.assertIs(owner.psu_inst, replacement)
            session = monitor.registry.get("psu")
            self.assertIs(session.handle, replacement)
            self.assertIs(session.resource_manager, owner.resource_managers["psu"])
            self.assertIs(session.io_lock, owner.psu_lock)
            old.close.assert_called_once_with()
        finally:
            monitor._reconnect_timer.stop()
            monitor.deleteLater()

if __name__ == "__main__":
    unittest.main()
