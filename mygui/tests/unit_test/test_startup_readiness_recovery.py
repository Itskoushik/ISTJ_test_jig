"""Mocked regressions for startup readiness, async discovery, and abort gating."""
import ast
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PyQt5.QtCore import QThread
from core import dmm_reader
from core.stm32_commands import STM32RelayController
from devices.instrument_registry import InstrumentRegistry
from screens import full_test_screen, single_test_interface
from tests.unit_test.source_reading import read_python_source


class StartupAndRecoveryTests(unittest.TestCase):
    SCREENS = (
        single_test_interface.SingleTestScreen,
        full_test_screen.FullTestScreen,
    )

    def setUp(self):
        # These tests inject the controller/session behavior they need. Do not
        # let a process-wide registry left by another module silently replace
        # their mocked serial cache during prepare_and_sync().
        self._istj_session_registry = STM32RelayController._session_registry
        STM32RelayController.register_session_registry(None)

    def tearDown(self):
        STM32RelayController.register_session_registry(self._istj_session_registry)

    def _startup_screen(self):
        psu = MagicMock()
        events = []
        def query(command):
            events.append(f"PSU {command}")
            return "RIGOL,DP832,PSU0001,1.0" if command == "*IDN?" else "1"
        psu.query.side_effect = query
        psu.write.side_effect = lambda command: events.append(f"PSU {command}")
        scope_inst = MagicMock()
        scope_inst.query.return_value = "TEKTRONIX,MSO,1234,1.0"
        signal = SimpleNamespace(emit=MagicMock())
        screen = SimpleNamespace(
            abort_event=threading.Event(),
            device_listeners=[], voltage_monitor_thread=None,
            voltage_stop_event=threading.Event(), voltage_value=0.0, current_value=0.0,
            voltage_label_refresh_signal=SimpleNamespace(emit=MagicMock()),
            psu_inst=psu, psu_lock=threading.Lock(), rm=object(),
            find_psu=MagicMock(), osc_conn=SimpleNamespace(
                instrument=scope_inst, close_instrument_only=MagicMock(),
                _is_oscilloscope=MagicMock(return_value=True),
            ),
            log_signal=signal,
            _emit_startup_hardware_status=lambda device, connected: signal.emit(
                f"{device} {'Connected' if connected else 'Connection Failed'}", not connected
            ),
        )
        screen._psu_transaction = full_test_screen.FullTestScreen._psu_transaction.__get__(screen)
        screen._ensure_startup_ch3 = full_test_screen.FullTestScreen._ensure_startup_ch3.__get__(screen)
        screen._events = events
        return screen

    def _prepare_startup(self, screen_type, screen):
        # These unit tests exercise the screen's own setup. Application-wide
        # DeviceMonitor state is covered by the CH3 lifecycle tests.
        apx_ready = getattr(screen, "_apx_validation_ok", True)
        with patch.object(single_test_interface.QApplication, "instance", return_value=None), \
             patch("devices.apx_analyzer.validate_registered_apx_session",
                   return_value=(apx_ready, "mock APx not ready")):
            return screen_type._prepare_startup_hardware(screen)

    def test_startup_collects_independent_failures_including_istj_after_apx_failure(self):
        for screen_type in self.SCREENS:
            with self.subTest(screen=screen_type.__name__):
                screen = self._startup_screen()
                screen._apx_validation_ok = False
                with patch.object(dmm_reader, "validate_dmm_for_startup", return_value=False) as dmm, \
                     patch.object(STM32RelayController, "prepare_and_sync",
                                  return_value="CONTROLLER_UNAVAILABLE") as istj:
                    ready, error = self._prepare_startup(screen_type, screen)

                self.assertFalse(ready)
                self.assertIn("APx", error)
                self.assertIn("DMM", error)
                self.assertIn("ISTJ Controller", error)
                self.assertTrue(screen._events)
                dmm.assert_called_once()
                istj.assert_called_once()
                self.assertIn(
                    ("APx Connection Failed", True),
                    [call.args for call in screen.log_signal.emit.call_args_list],
                )

    def test_four_precheck_cycles_keep_apx_and_dmm_failures_independent(self):
        # Simulate returning to Connection Screen and retrying Single/Full Test
        # with different disconnected devices over four consecutive cycles.
        cycles = (
            (False, True, {"APx"}),
            (True, False, {"DMM"}),
            (False, False, {"APx", "DMM"}),
            (True, True, set()),
        )
        for screen_type in self.SCREENS:
            for index, (apx_ok, dmm_ok, expected_failures) in enumerate(cycles, 1):
                with self.subTest(screen=screen_type.__name__, cycle=index):
                    screen = self._startup_screen()
                    screen._apx_validation_ok = apx_ok

                    def status(device, connected):
                        screen._startup_hardware_status[device] = connected

                    screen._emit_startup_hardware_status = status
                    with patch.object(dmm_reader, "validate_dmm_for_startup",
                                      return_value=dmm_ok), \
                         patch.object(STM32RelayController, "prepare_and_sync",
                                      return_value="SYNC_CONFIRMED"):
                        ready, detail = self._prepare_startup(screen_type, screen)

                    actual_failures = {
                        name for name, connected in screen._startup_hardware_status.items()
                        if connected is False
                    }
                    self.assertEqual(actual_failures, expected_failures)
                    self.assertEqual(ready, not expected_failures, detail)
                    if not apx_ok:
                        self.assertIn("APx", detail)
                    else:
                        self.assertNotIn("APx", detail)
                    if not dmm_ok:
                        self.assertIn("DMM", detail)
                    else:
                        self.assertNotIn("DMM", detail)

    def test_apx_precheck_failure_recovers_psu_transport_without_retiring_old_handle(self):
        for screen_type in self.SCREENS:
            with self.subTest(screen=screen_type.__name__):
                screen = self._startup_screen()
                screen._apx_validation_ok = False
                manager = MagicMock()
                old = MagicMock()
                old.resource_name = "USB0::0x1AB1::0x0E11::SERIAL::INSTR"
                old.query.side_effect = OSError("VI_ERROR_IO after USB device removal")
                candidate = MagicMock()
                candidate.resource_name = old.resource_name
                candidate.query.side_effect = lambda command: (
                    "RIGOL TECHNOLOGIES,DP832,SERIAL,1.0"
                    if command == "*IDN?" else "ON"
                )
                owner = SimpleNamespace(
                    psu_inst=old,
                    psu_lock=screen.psu_lock,
                    psu_connection=old.resource_name,
                    psu_identity="RIGOL TECHNOLOGIES,DP832,SERIAL,1.0",
                    resource_managers={"psu": manager},
                )
                screen.psu_owner = owner
                screen.psu_inst = old
                screen.rm = manager

                with patch.object(dmm_reader, "validate_dmm_for_startup", return_value=True), \
                     patch.object(STM32RelayController, "prepare_and_sync",
                                  return_value="SYNC_CONFIRMED"), \
                     patch("psu.psu_helpers.open_fresh_dp832_session",
                           return_value=(candidate, old.resource_name,
                                         owner.psu_identity)) as recover:
                    ready, error = self._prepare_startup(screen_type, screen)

                self.assertFalse(ready)
                self.assertIn("APx", error)
                self.assertNotIn("PSU", error)
                self.assertIs(owner.psu_inst, candidate)
                self.assertIs(owner.previous_psu_inst, old)
                self.assertIs(screen.psu_inst, candidate)
                old.close.assert_not_called()
                recover.assert_called_once()

    def test_apx_registry_health_requires_same_owner_and_registry_handle(self):
        from devices.apx_analyzer import APX_SESSION_OWNER, validate_registered_apx_session
        from devices.instrument_registry import InstrumentRegistry

        registry = InstrumentRegistry()
        handle = object()
        registry.publish("audio_analyzer", handle, identity="APx500 COM object")
        owner = SimpleNamespace(handle=handle, valid=True)
        with patch("devices.apx_analyzer.apx_session_health",
                   return_value=("healthy", "9.2", handle)), \
             patch("devices.apx_analyzer._apx_process_count", return_value=1), \
             patch.object(APX_SESSION_OWNER, "snapshot", return_value=owner):
            self.assertEqual(validate_registered_apx_session(registry), (True, ""))

        mismatched_registry = InstrumentRegistry()
        mismatched_registry.publish("audio_analyzer", object(), identity="APx500 COM object")
        with patch("devices.apx_analyzer.apx_session_health",
                   return_value=("healthy", "9.2", handle)), \
             patch("devices.apx_analyzer._apx_process_count", return_value=1), \
             patch.object(APX_SESSION_OWNER, "snapshot", return_value=owner):
            ok, reason = validate_registered_apx_session(mismatched_registry)
        self.assertFalse(ok)
        self.assertIn("not the healthy session", reason)

    def test_apx_precheck_skips_blocking_api_probe_when_process_is_absent(self):
        from devices.apx_analyzer import APX_SESSION_OWNER, validate_registered_apx_session
        from devices.instrument_registry import InstrumentRegistry

        registry = InstrumentRegistry()
        handle = object()
        registry.publish("audio_analyzer", handle, identity="APx500 COM object")
        owner = SimpleNamespace(handle=handle, valid=True, generation=7)
        with patch.object(APX_SESSION_OWNER, "snapshot", return_value=owner), \
             patch("devices.apx_analyzer._apx_process_count", return_value=0), \
             patch("devices.apx_analyzer.apx_session_health") as health, \
             patch.object(APX_SESSION_OWNER, "invalidate_current", return_value=True) as invalidate:
            ready, reason = validate_registered_apx_session(registry)

        self.assertFalse(ready)
        self.assertIn("not running", reason)
        health.assert_not_called()
        invalidate.assert_called_once_with(
            handle,
            "APx process is not running during startup readiness validation",
            expected_generation=7,
        )

    def test_startup_sync_failure_gates_sequence_and_success_allows_it(self):
        for screen_type in self.SCREENS:
            with self.subTest(screen=screen_type.__name__):
                screen = self._startup_screen()
                with patch.object(dmm_reader, "validate_dmm_for_startup", return_value=True), \
                     patch.object(STM32RelayController, "prepare_and_sync",
                                  side_effect=lambda **_kwargs:
                                      screen._events.append("ISTJ SYNC") or "CONTROLLER_UNAVAILABLE"), \
                     patch.object(STM32RelayController, "set_default_states") as reset:
                    ready, error = self._prepare_startup(screen_type, screen)
                    self.assertFalse(ready)
                    self.assertIn("ISTJ Controller", error)
                    self.assertLess(screen._events.index("PSU OUTP? CH3"), screen._events.index("ISTJ SYNC"))
                    reset.assert_not_called()

                button = SimpleNamespace(setEnabled=MagicMock())
                gated_screen = SimpleNamespace(
                    abort_event=threading.Event(),
                    test_running=False, start_btn=button, abort_btn=button,
                    back_btn=button, log_signal=SimpleNamespace(emit=MagicMock()),
                )
                module = (single_test_interface if screen_type is single_test_interface.SingleTestScreen
                          else full_test_screen)
                with patch.object(module, "show_startup_failure_dialog") as dialog:
                    screen_type._on_startup_prepared(gated_screen, False, error)
                dialog.assert_called_once_with(gated_screen)
                self.assertFalse(hasattr(gated_screen, "init_thread"))

                screen = self._startup_screen()
                with patch.object(dmm_reader, "validate_dmm_for_startup", return_value=True), \
                     patch.object(STM32RelayController, "prepare_and_sync",
                                  side_effect=lambda **_kwargs:
                                      screen._events.append("ISTJ SYNC") or "SYNC_CONFIRMED"):
                    ready, error = self._prepare_startup(screen_type, screen)
                self.assertTrue(ready, error)
                self.assertLess(screen._events.index("PSU OUTP? CH3"), screen._events.index("ISTJ SYNC"))

    def test_full_test_ch3_setup_failure_stops_before_sync_and_test_handoff(self):
        screen = self._startup_screen()
        screen.psu_inst.query.side_effect = lambda command: (
            "RIGOL,DP832,PSU0001,1.0" if command == "*IDN?"
            else "UNKNOWN" if command == "OUTP? CH3" else ""
        )
        with patch.object(dmm_reader, "validate_dmm_for_startup", return_value=True), \
             patch.object(STM32RelayController, "prepare_and_sync") as sync:
            ready, error = self._prepare_startup(full_test_screen.FullTestScreen, screen)

        self.assertFalse(ready)
        self.assertIn("PSU", error)
        sync.assert_not_called()

        button = lambda: SimpleNamespace(setEnabled=MagicMock())
        gated_screen = SimpleNamespace(
            abort_event=threading.Event(), test_running=True,
            start_btn=button(), abort_btn=button(), back_btn=button(),
            log_signal=SimpleNamespace(emit=MagicMock()),
            _launch_initialization_timed=MagicMock(),
        )
        with patch.object(full_test_screen, "show_startup_failure_dialog") as dialog:
            full_test_screen.FullTestScreen._on_startup_prepared(gated_screen, ready, error)
        dialog.assert_called_once_with(gated_screen)
        gated_screen._launch_initialization_timed.assert_not_called()
        self.assertFalse(hasattr(gated_screen, "init_thread"))
        self.assertFalse(hasattr(gated_screen, "psu_thread"))

    def test_full_test_startup_continues_after_ch3_already_on_or_verified_on(self):
        for ch3_states in (("ON",), ("OFF", "1")):
            with self.subTest(ch3_states=ch3_states):
                screen = self._startup_screen()
                state_iter = iter(ch3_states)

                def query(command):
                    screen._events.append(f"PSU {command}")
                    if command == "*IDN?":
                        return "RIGOL,DP832,PSU0001,1.0"
                    if command.lstrip(":") == "OUTP? CH3":
                        return next(state_iter)
                    return ""

                screen.psu_inst.query.side_effect = query
                with patch.object(dmm_reader, "validate_dmm_for_startup", return_value=True), \
                     patch.object(STM32RelayController, "prepare_and_sync",
                                  return_value="SYNC_CONFIRMED") as sync:
                    ready, error = self._prepare_startup(
                        full_test_screen.FullTestScreen, screen,
                    )

                self.assertTrue(ready, error)
                sync.assert_called_once()
                ch3_on_commands = [
                    command for command in screen._events
                    if command == "PSU OUTP CH3,ON"
                ]
                self.assertEqual(len(ch3_on_commands), int(ch3_states[0] == "OFF"))

    def test_dmm_discovery_is_worker_owned_not_called_from_start_button_handler(self):
        for module, screen_type in (
            (single_test_interface, single_test_interface.SingleTestScreen),
            (full_test_screen, full_test_screen.FullTestScreen),
        ):
            tree = ast.parse(read_python_source(module.__file__))
            cls = next(n for n in tree.body if isinstance(n, ast.ClassDef)
                       and n.name == screen_type.__name__)
            start = next(n for n in cls.body if isinstance(n, ast.FunctionDef)
                         and n.name == "start_test")
            self.assertFalse(any(
                isinstance(n, ast.Attribute) and n.attr == "validate_dmm_for_startup"
                for n in ast.walk(start)
            ))
            worker = module.StartupPreparationThread
            self.assertTrue(issubclass(worker, QThread))
            self.assertIsNotNone(worker.run)

    def test_startup_preparation_executes_on_a_qthread(self):
        for module in (single_test_interface, full_test_screen):
            with self.subTest(module=module.__name__):
                main_thread = threading.get_ident()
                worker_thread_ids = []
                screen = SimpleNamespace(
                    _prepare_startup_hardware=lambda: worker_thread_ids.append(threading.get_ident())
                    or (True, ""),
                )
                worker = module.StartupPreparationThread(screen)
                worker.start()
                self.assertTrue(worker.wait(3000))
                self.assertEqual(len(worker_thread_ids), 1)
                self.assertNotEqual(worker_thread_ids[0], main_thread)

    def test_stale_startup_completion_cannot_advance_a_new_test_generation(self):
        for screen_type in self.SCREENS:
            with self.subTest(screen=screen_type.__name__):
                current_worker = object()
                screen = SimpleNamespace(
                    _test_generation=2,
                    _startup_preparation_thread=current_worker,
                    _on_startup_prepared=MagicMock(),
                )
                screen_type._on_startup_prepared_for_generation(
                    screen, 1, object(), True, "",
                )
                screen._on_startup_prepared.assert_not_called()

    def test_next_generation_releases_only_completed_worker_references(self):
        class Worker:
            def __init__(self, running):
                self.running = running

            def isRunning(self):
                return self.running

        for screen_type in self.SCREENS:
            with self.subTest(screen=screen_type.__name__):
                completed = Worker(False)
                active = Worker(True)
                screen = SimpleNamespace(
                    init_thread=completed,
                    psu_thread=active,
                    _abort_wait_thread=Worker(False),
                )
                screen_type._release_completed_worker_refs(screen)
                self.assertIsNone(screen.init_thread)
                self.assertIs(screen.psu_thread, active)
                self.assertIsNone(screen._abort_wait_thread)

    def test_startup_cancellation_after_psu_probe_stops_later_stages(self):
        for screen_type in self.SCREENS:
            with self.subTest(screen=screen_type.__name__):
                screen = self._startup_screen()
                screen.psu_inst.query.side_effect = lambda _command: (
                    screen.abort_event.set() or "RIGOL,DP832,PSU0001,1.0"
                )
                with patch.object(dmm_reader, "validate_dmm_for_startup") as dmm, \
                     patch.object(STM32RelayController, "prepare_and_sync") as relay:
                    ready, error = self._prepare_startup(screen_type, screen)
                self.assertFalse(ready)
                self.assertIn("cancelled after PSU discovery", error)
                dmm.assert_not_called()
                relay.assert_not_called()

    def test_wrong_responsive_psu_is_preserved_when_precheck_fails(self):
        for screen_type in self.SCREENS:
            with self.subTest(screen=screen_type.__name__):
                screen = self._startup_screen()
                stale = screen.psu_inst
                stale.query.side_effect = lambda command: (
                    "OTHER,MODEL,123,1.0" if command == "*IDN?" else "1"
                )
                fresh = MagicMock()
                fresh.query.side_effect = lambda command: (
                    "RIGOL,DP832,PSU0002,1.0" if command == "*IDN?" else "1"
                )
                screen.find_psu.return_value = fresh
                with patch.object(dmm_reader, "validate_dmm_for_startup", return_value=True), \
                     patch.object(STM32RelayController, "prepare_and_sync",
                                  return_value="SYNC_CONFIRMED"):
                    ready, error = self._prepare_startup(screen_type, screen)
                self.assertFalse(ready)
                stale.close.assert_not_called()
                screen.find_psu.assert_not_called()
                self.assertIs(screen.psu_inst, stale)
                fresh.close.assert_not_called()

    def test_wrong_responsive_scope_is_preserved_when_precheck_fails(self):
        for module, screen_type in (
            (single_test_interface, single_test_interface.SingleTestScreen),
            (full_test_screen, full_test_screen.FullTestScreen),
        ):
            with self.subTest(screen=screen_type.__name__):
                screen = self._startup_screen()
                stale = screen.osc_conn
                stale.instrument.query.return_value = "OTHER,VENDOR,1234,1.0"
                stale._is_oscilloscope.return_value = False
                replacement = MagicMock()
                replacement.discover_and_connect.return_value = True
                replacement.instrument.query.return_value = "TEKTRONIX,TBS,5678,1.0"
                with patch("devices.oscilloscope_connection.OscilloscopeConnection",
                           return_value=replacement) as scope_factory, \
                     patch.object(dmm_reader, "validate_dmm_for_startup", return_value=True), \
                     patch.object(STM32RelayController, "prepare_and_sync",
                                  return_value="SYNC_CONFIRMED"):
                    ready, error = self._prepare_startup(screen_type, screen)
                self.assertFalse(ready)
                stale.close_instrument_only.assert_not_called()
                replacement.discover_and_connect.assert_not_called()
                scope_factory.assert_not_called()
                self.assertIs(screen.osc_conn, stale)

    def test_dmm_precheck_uses_registry_handle_and_preserves_failed_session(self):
        old_cache = MagicMock(name="old DMM cache")
        old_owner_handle = MagicMock(name="old owner DMM")
        dmm = MagicMock(name="registry DMM")
        dmm.timeout = 5000
        dmm.query.return_value = "RIGOL TECHNOLOGIES,DM3068,SN-42,1.0"
        manager = object()
        registry = InstrumentRegistry()
        registry.publish(
            "dmm", dmm, resource_name="USB::DMM", identity=dmm.query.return_value,
            resource_manager=manager, io_lock=dmm_reader._dmm_lock,
        )
        owner = SimpleNamespace(dmm_connection=old_owner_handle)
        screen = SimpleNamespace(instrument_registry=registry, psu_owner=owner)
        before = registry.get("dmm")

        with patch.object(dmm_reader, "_dmm", old_cache), patch.object(
                dmm_reader, "_rm", object()):
            self.assertTrue(dmm_reader.validate_dmm_for_startup(screen))
            self.assertIs(dmm_reader._dmm, dmm)
            self.assertIs(dmm_reader._rm, manager)

        self.assertEqual(registry.get("dmm"), before)
        self.assertIs(owner.dmm_connection, dmm)
        self.assertEqual(dmm.timeout, 5000)
        dmm.close.assert_not_called()

        failed_handle = MagicMock(name="failed published DMM")
        failed_handle.timeout = 5000
        failed_handle.query.side_effect = OSError("USB read failed")
        failed_registry = InstrumentRegistry()
        failed_registry.publish(
            "dmm", failed_handle, resource_name="USB::DMM",
            identity="RIGOL TECHNOLOGIES,DM3068,SN-43,1.0",
            io_lock=dmm_reader._dmm_lock,
        )
        retained_owner = SimpleNamespace(dmm_connection=old_owner_handle)
        failed_screen = SimpleNamespace(
            instrument_registry=failed_registry, psu_owner=retained_owner,
        )
        failed_before = failed_registry.get("dmm")
        with patch.object(dmm_reader, "_dmm", old_cache):
            self.assertFalse(dmm_reader.validate_dmm_for_startup(failed_screen))
            self.assertIs(dmm_reader._dmm, old_cache)
        self.assertEqual(failed_registry.get("dmm"), failed_before)
        self.assertIs(retained_owner.dmm_connection, old_owner_handle)
        failed_handle.close.assert_not_called()

    def test_single_and_full_prechecks_use_registry_scope_instead_of_cached_wrapper(self):
        for screen_type in self.SCREENS:
            with self.subTest(screen=screen_type.__name__):
                screen = self._startup_screen()
                cached_wrapper = screen.osc_conn
                cached_instrument = cached_wrapper.instrument
                registry_scope = MagicMock(name="registry scope")
                registry_scope.timeout = 4000
                registry_scope.query.return_value = "TEKTRONIX,MSO58,SCOPE-42,1.0"
                dmm = MagicMock(name="registry DMM")
                dmm.timeout = 3000
                dmm.query.return_value = "RIGOL TECHNOLOGIES,DM3068,DMM-42,1.0"
                registry = InstrumentRegistry()
                registry.publish(
                    "dmm", dmm, resource_name="USB::DMM",
                    identity=dmm.query.return_value,
                    io_lock=dmm_reader._dmm_lock,
                )
                registry.publish(
                    "oscilloscope", registry_scope, resource_name="USB::SCOPE",
                    identity=registry_scope.query.return_value,
                )
                screen.instrument_registry = registry
                apx_ready = (True, "")
                with patch.object(dmm_reader, "_dmm", None), \
                     patch.object(dmm_reader, "_rm", None), \
                     patch("devices.apx_analyzer.validate_registered_apx_session",
                           return_value=apx_ready), \
                     patch.object(STM32RelayController, "prepare_and_sync",
                                  return_value="SYNC_CONFIRMED"):
                    ready, error = screen_type._prepare_startup_hardware(screen)

                self.assertTrue(ready, error)
                self.assertIs(screen.osc_conn.instrument, registry_scope)
                self.assertIs(registry.get("oscilloscope").handle, registry_scope)
                self.assertEqual(registry_scope.timeout, 4000)
                registry_scope.query.assert_called_once_with("*IDN?")
                cached_instrument.query.assert_not_called()
                cached_instrument.close.assert_not_called()

    def test_scope_precheck_transport_failure_keeps_registry_and_cached_instances(self):
        from devices.oscilloscope_connection import validate_oscilloscope_for_startup

        current_scope = MagicMock(name="registry scope")
        current_scope.timeout = 4500
        current_scope.query.side_effect = OSError("USB read failed")
        cached_scope = MagicMock(name="cached scope")
        cached_wrapper = SimpleNamespace(instrument=cached_scope)
        registry = InstrumentRegistry()
        registry.publish(
            "oscilloscope", current_scope, resource_name="USB::SCOPE",
            identity="TEKTRONIX,MSO58,SCOPE-55,1.0",
        )
        before = registry.get("oscilloscope")
        screen = SimpleNamespace(
            instrument_registry=registry, osc_conn=cached_wrapper, psu_owner=None,
        )

        self.assertFalse(validate_oscilloscope_for_startup(screen))

        self.assertIs(screen.osc_conn, cached_wrapper)
        self.assertEqual(registry.get("oscilloscope"), before)
        self.assertEqual(current_scope.timeout, 4500)
        current_scope.close.assert_not_called()
        cached_scope.query.assert_not_called()

    def test_releasing_test_scope_preserves_registry_owned_instrument(self):
        from devices.oscilloscope_connection import release_test_oscilloscope

        shared_scope = MagicMock(name="shared scope")
        registry = InstrumentRegistry()
        registry.publish(
            "oscilloscope", shared_scope, resource_name="USB::SCOPE",
            identity="TEKTRONIX,MSO58,SCOPE-55,1.0",
        )
        wrapper = MagicMock(instrument=shared_scope)
        screen = SimpleNamespace(
            instrument_registry=registry, psu_owner=None, osc_conn=wrapper,
        )

        release_test_oscilloscope(screen)

        self.assertIsNone(screen.osc_conn)
        self.assertIs(registry.get("oscilloscope").handle, shared_scope)
        wrapper.close_instrument_only.assert_not_called()
        shared_scope.close.assert_not_called()

    def test_releasing_test_scope_closes_unpublished_local_instrument(self):
        from devices.oscilloscope_connection import release_test_oscilloscope

        local_scope = MagicMock(name="local scope")
        wrapper = MagicMock(instrument=local_scope)
        screen = SimpleNamespace(
            instrument_registry=None, psu_owner=None, osc_conn=wrapper,
        )

        release_test_oscilloscope(screen)

        self.assertIsNone(screen.osc_conn)
        wrapper.close_instrument_only.assert_called_once_with()

    def test_calibration_reject_restores_controls_without_initialization(self):
        for module, screen_type in (
            (single_test_interface, single_test_interface.SingleTestScreen),
            (full_test_screen, full_test_screen.FullTestScreen),
        ):
            with self.subTest(screen=screen_type.__name__):
                button = lambda: SimpleNamespace(setEnabled=MagicMock())
                screen = SimpleNamespace(
                    abort_event=threading.Event(), test_running=True,
                    start_btn=button(), abort_btn=button(), back_btn=button(),
                    lock_btn=button(), log_signal=SimpleNamespace(emit=MagicMock()),
                    is_junction_box_mode=MagicMock(return_value=False),
                    alhx_combo=SimpleNamespace(currentText=lambda: "N200 - ALH2"),
                    alhx_serial=SimpleNamespace(text=lambda: "SN123"),
                    mod_combo=SimpleNamespace(text=lambda: "02"),
                    session_name="Operator", session_id="123",
                    logger=SimpleNamespace(log=MagicMock()),
                    log_text=SimpleNamespace(clear=MagicMock()),
                    _launch_initialization_timed=MagicMock(),
                    _release_startup_monitor=MagicMock(),
                )
                if screen_type is single_test_interface.SingleTestScreen:
                    screen.jbox_combo = SimpleNamespace(currentText=lambda: "No Junction Box")
                    screen.jbox_serial = SimpleNamespace(text=lambda: "")
                    screen.mod_jbox_combo = SimpleNamespace(text=lambda: "")
                with patch.object(module, "CalibrationPopup") as calibration, \
                     patch.object(module, "set_generator_scale_factor"), \
                     patch.object(module, "create_model_report"), \
                     patch.object(module, "write_excel"), \
                     patch.object(module, "install_tuning_hooks", create=True), \
                     patch.object(module, "install_apx_recovery_hooks", create=True), \
                     patch.object(module, "install_relay_hooks", create=True):
                    calibration.return_value.exec_.return_value = module.QDialog.Rejected
                    screen_type._on_startup_prepared(screen, True, "")
                self.assertFalse(screen.test_running)
                screen.start_btn.setEnabled.assert_called_with(True)
                screen.abort_btn.setEnabled.assert_called_with(True)
                screen.back_btn.setEnabled.assert_called_with(True)
                screen._launch_initialization_timed.assert_not_called()

    def test_failed_abort_cleanup_keeps_hardware_actions_disabled_without_retry_ui(self):
        for screen_type in self.SCREENS:
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(
                    _abort_report_request=None, _abort_report_finished=False,
                    _abort_discard_pending=False,
                    _popup_queue_lock=threading.Lock(), _popup_queue=[], _popup_busy=True,
                    _abort_psu_off_results={1: False, 2: True},
                    _abort_apx_shutdown_ok=True, _abort_relay_reset_result="failed",
                    _abort_worker=SimpleNamespace(error=None), _exit_pending=False,
                    _abort_terminal=True,
                    start_btn=MagicMock(), back_btn=MagicMock(), abort_btn=MagicMock(),
                    log_signal=SimpleNamespace(emit=MagicMock()),
                )
                screen_type._on_abort_finished(screen)
                self.assertTrue(screen._abort_terminal)
                screen.start_btn.setEnabled.assert_called_with(False)
                screen.back_btn.setEnabled.assert_called_with(False)
                screen.abort_btn.setEnabled.assert_called_with(False)
                self.assertFalse(hasattr(screen, "cleanup_retry_btn"))
                self.assertTrue(any(
                    "Hardware actions remain disabled" in call.args[0]
                    for call in screen.log_signal.emit.call_args_list
                ))

    def test_successful_abort_cleanup_releases_start_guard_for_both_screens(self):
        for screen_type in self.SCREENS:
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(
                    _abort_report_request=None, _abort_report_finished=False,
                    _abort_discard_pending=False,
                    _popup_queue_lock=threading.Lock(), _popup_queue=[], _popup_busy=True,
                    _abort_psu_off_results={1: True, 2: True},
                    _abort_apx_shutdown_ok=True, _abort_relay_reset_result="success",
                    _abort_worker=SimpleNamespace(error=None), _exit_pending=False,
                    _abort_terminal=True, _abort_request_in_progress=True,
                    _test_lifecycle_active=True, test_running=False,
                    abort_event=threading.Event(),
                    start_btn=MagicMock(), back_btn=MagicMock(), abort_btn=MagicMock(),
                    log_signal=SimpleNamespace(emit=MagicMock()),
                    logs_history=[], log_text=MagicMock(),
                    _log_start_latency=MagicMock(),
                    config_locked=False, show_validation_error=MagicMock(),
                )
                screen.abort_event.set()
                screen_type._on_abort_finished(screen)

                self.assertFalse(screen._abort_terminal)
                self.assertFalse(screen._abort_request_in_progress)
                self.assertFalse(screen._test_lifecycle_active)
                self.assertTrue(screen.abort_event.is_set())

                # Reaching ordinary configuration validation proves the
                # stale abort-terminal guard no longer consumes Start clicks.
                screen_type.start_test(screen)
                screen.show_validation_error.assert_called_once()

    def test_relay_sweep_invalidates_cache_after_confirmed_serial_failure(self):
        class DeadSerial:
            is_open = True
            port = "COM88"
            def close(self):
                self.is_open = False

        old = (STM32RelayController._cached_port,
               STM32RelayController._default_state_conn,
               STM32RelayController._active_screen)
        try:
            screen = SimpleNamespace(abort_event=threading.Event(), abort_test_internal=MagicMock())
            STM32RelayController._cached_port = "COM88"
            STM32RelayController._default_state_conn = DeadSerial()
            STM32RelayController.register_screen(screen)
            with patch.object(STM32RelayController, "_send_on_open_conn", return_value=False), \
                 patch.object(STM32RelayController, "_prompt_relay_reset_retry_or_abort",
                              return_value="abort"):
                with self.assertRaisesRegex(Exception, "TEST_ABORTED_BY_USER"):
                    STM32RelayController.set_default_states()
            self.assertIsNone(STM32RelayController._cached_port)
            self.assertIsNone(STM32RelayController._default_state_conn)
        finally:
            STM32RelayController._cached_port, STM32RelayController._default_state_conn, \
                STM32RelayController._active_screen = old


if __name__ == "__main__":
    unittest.main()
