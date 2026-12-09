import threading
import unittest
import io
from contextlib import redirect_stdout
from unittest.mock import patch
from types import SimpleNamespace

from core import relay_hooks, relay_state_tracker as tracker_module
from core.relay_state_tracker import RelayStateTracker
from core.stm32_commands import STM32RelayController
from devices.instrument_registry import InstrumentRegistry
from screens.full_test_screen import FullTestScreen


class FullTestRelayStateTrackerTests(unittest.TestCase):
    def setUp(self):
        RelayStateTracker.clear()

    def tearDown(self):
        RelayStateTracker.clear()

    def test_explicit_registry_covers_every_single_group_state_command(self):
        command_names = {
            name for name in dir(STM32RelayController)
            if name.startswith("set_") and name not in {
                "set_default_states", "set_default_states_jb"
            }
        }
        self.assertEqual(command_names, set(tracker_module._COMMAND_STATES))

    def test_binary_relay_latest_state_replaces_previous_state(self):
        RelayStateTracker.record("set_j13_on", STM32RelayController.set_j13_on)
        RelayStateTracker.record("set_j13_off", STM32RelayController.set_j13_off)
        RelayStateTracker.record("set_j13_on", STM32RelayController.set_j13_on)
        self.assertEqual(RelayStateTracker.snapshot(), {"j13": "ON"})

    def test_two_state_relay_tracks_local_and_remote(self):
        RelayStateTracker.record("set_s23_local", STM32RelayController.set_s23_local)
        RelayStateTracker.record("set_s23_remote", STM32RelayController.set_s23_remote)
        RelayStateTracker.record("set_s23_local", STM32RelayController.set_s23_local)
        self.assertEqual(RelayStateTracker.snapshot(), {"s23": "LOCAL"})

    def test_three_state_relay_tracks_each_supported_state(self):
        for name in ("set_s31_8ohm", "set_s31_neutral", "set_s31_600ohm"):
            RelayStateTracker.record(name, getattr(STM32RelayController, name))
        self.assertEqual(RelayStateTracker.snapshot(), {"s31": "600OHM"})

    def test_interleaved_states_preserve_independent_latest_states(self):
        sequence = (
            "set_s31_8ohm", "set_j13_on", "set_s23_remote",
            "set_s31_neutral", "set_j13_off", "set_s28_600ohms",
            "set_s31_600ohm",
        )
        for name in sequence:
            RelayStateTracker.record(name, getattr(STM32RelayController, name))
        self.assertEqual(RelayStateTracker.snapshot(), {
            "s31": "600OHM", "j13": "OFF", "s23": "REMOTE", "s28": "600OHM",
        })

    def test_repeated_identical_command_does_not_duplicate_group(self):
        for _ in range(4):
            RelayStateTracker.record("set_j13_on", STM32RelayController.set_j13_on)
        with RelayStateTracker._lock:
            self.assertEqual(RelayStateTracker._order, ["j13"])

    def test_default_states_are_retained_without_running_a_reset_sweep(self):
        for name in ("set_j13_off", "set_s23_local", "set_s31_neutral", "set_s28_neutral"):
            RelayStateTracker.record(name, getattr(STM32RelayController, name))
        expected = [
            STM32RelayController.set_j13_off,
            STM32RelayController.set_s23_local,
            STM32RelayController.set_s31_neutral,
            STM32RelayController.set_s28_neutral,
        ]
        sent = []
        with patch.object(STM32RelayController, "wait_until_ready", return_value="SYNC_CONFIRMED"), \
             patch.object(STM32RelayController, "set_default_states") as reset, \
             patch.object(STM32RelayController, "send_with_retry", side_effect=lambda fn: sent.append(fn) or True):
            self.assertTrue(RelayStateTracker.restore_all(delay=0))
        reset.assert_not_called()
        self.assertEqual(sent, expected)

    def test_restore_uses_latest_command_per_group_and_readiness_first(self):
        for name in ("set_s31_8ohm", "set_j13_on", "set_s31_600ohm", "set_j13_off"):
            RelayStateTracker.record(name, getattr(STM32RelayController, name))
        events = []
        with patch.object(STM32RelayController, "wait_until_ready", side_effect=lambda **kw: events.append("ready") or "SYNC_CONFIRMED"), \
             patch.object(STM32RelayController, "send_with_retry", side_effect=lambda fn: events.append(fn.__name__) or True):
            self.assertTrue(RelayStateTracker.restore_all(delay=0))
        self.assertEqual(events, ["ready", "set_s31_600ohm", "set_j13_off"])

    def test_failed_restore_reports_exact_group_state_and_returns_false(self):
        RelayStateTracker.record("set_s31_600ohm", STM32RelayController.set_s31_600ohm)
        with patch.object(STM32RelayController, "wait_until_ready", return_value="SYNC_CONFIRMED"), \
             patch.object(STM32RelayController, "send_with_retry", return_value=False):
            self.assertFalse(RelayStateTracker.restore_all(delay=0))
        self.assertEqual(RelayStateTracker.snapshot(), {"s31": "600OHM"})
        self.assertEqual(RelayStateTracker.last_restore_failures, ["s31 (600OHM)"])

    def test_failed_hook_command_does_not_replace_last_acknowledged_state(self):
        RelayStateTracker.record("set_j13_on", STM32RelayController.set_j13_on)
        calls = []

        def failed_send(cls, command, retries=3):
            calls.append(command.__name__)
            return False

        screen = SimpleNamespace(
            _psu_ready_event=threading.Event(),
            log_signal=SimpleNamespace(emit=lambda *args: None),
            check_abort=lambda: None,
        )
        screen._psu_ready_event.set()
        original_send = STM32RelayController.send_with_retry
        with patch.object(relay_hooks, "_original_send_with_retry", failed_send), \
             patch.object(STM32RelayController, "send_with_retry", original_send):
            relay_hooks.install_relay_hooks(screen)
            try:
                self.assertFalse(STM32RelayController.send_with_retry(STM32RelayController.set_j13_off))
            finally:
                relay_hooks._screen_ref = None
        self.assertEqual(RelayStateTracker.snapshot(), {"j13": "ON"})
        self.assertEqual(calls, ["set_j13_off"])

    def test_retry_popup_does_not_release_psu_recovery_waiter(self):
        from PyQt5.QtWidgets import QDialog
        screen = SimpleNamespace(
            abort_event=threading.Event(), _psu_ready_event=threading.Event(),
            _relay_error_active=False, _skip_relay_reset_on_abort=False,
            _queue_popup=lambda *args, **kwargs: kwargs["callback"](QDialog.Accepted, None),
        )
        psu_waiter_released = threading.Event()
        waiter = threading.Thread(
            target=lambda: (screen._psu_ready_event.wait(), psu_waiter_released.set()),
            daemon=True,
        )
        waiter.start()
        previous = STM32RelayController._active_screen
        STM32RelayController._active_screen = screen
        try:
            result = STM32RelayController._handle_relay_command_failure()
        finally:
            STM32RelayController._active_screen = previous
        self.assertEqual(result, "retry")
        self.assertFalse(screen.abort_event.is_set())
        self.assertFalse(screen._psu_ready_event.is_set())
        self.assertTrue(screen._relay_ready_event.is_set())
        self.assertFalse(psu_waiter_released.is_set())
        screen._psu_ready_event.set()
        waiter.join(timeout=1)

    def test_popup_display_failure_is_recoverable_not_operator_abort(self):
        screen = SimpleNamespace(
            abort_event=threading.Event(), _psu_ready_event=threading.Event(),
            _relay_error_active=False, _skip_relay_reset_on_abort=False,
            _queue_popup=lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("UI unavailable")),
        )
        previous = STM32RelayController._active_screen
        STM32RelayController._active_screen = screen
        try:
            result = STM32RelayController._handle_relay_command_failure()
        finally:
            STM32RelayController._active_screen = previous
        self.assertEqual(result, "recovery_failed")
        self.assertFalse(screen.abort_event.is_set())
        self.assertFalse(screen._psu_ready_event.is_set())
        self.assertTrue(screen._relay_ready_event.is_set())

    def test_controller_unavailable_prevents_any_relay_command(self):
        RelayStateTracker.record("set_j13_on", STM32RelayController.set_j13_on)
        with patch.object(STM32RelayController, "wait_until_ready", return_value="CONTROLLER_UNAVAILABLE"), \
             patch.object(STM32RelayController, "send_with_retry") as send:
            self.assertFalse(RelayStateTracker.restore_all(delay=0))
        send.assert_not_called()
        self.assertEqual(RelayStateTracker.last_restore_failures, ["ALL (ISTJ CONTROLLER not ready)"])

    def test_psu_loss_recovery_orders_ch3_sync_restore_current_relay_then_ch1(self):
        events = []

        class PSU:
            ch3_states = iter(("0", "1"))
            def write(self, command):
                if command == "SOUR3:CURR:PROT 1.2":
                    events.append("CH3_OCP_LIMIT")
                elif command == "SOUR3:CURR:PROT:STAT ON":
                    events.append("CH3_OCP_ON")
                elif command == "SOUR1:CURR:PROT 2.8":
                    events.append("CH1_OCP_LIMIT")
                elif command == "SOUR1:CURR:PROT:STAT ON":
                    events.append("CH1_OCP_ON")
                elif command == ":OUTP CH3,ON":
                    events.append("CH3_ON")
                elif command == ":OUTP CH1,ON":
                    events.append("CH1_ON")

            def query(self, command):
                if command == ":OUTP? CH3":
                    state = next(self.ch3_states)
                    events.append("CH3_STATE_" + state)
                    return state
                if command == ":OUTP? CH1":
                    events.append("CH1_VERIFY")
                    return "1"
                raise AssertionError(command)

        psu = PSU()
        screen = SimpleNamespace(
            abort_event=threading.Event(),
            _psu_transaction=lambda operation: operation(psu),
            log_signal=SimpleNamespace(emit=lambda *args: None),
            _relay_recovery_pending_current_command=True,
            _pending_ch1_restore_after_relay=True,
            _ch1_output_enabled=False,
            voltage_stop_event=threading.Event(),
            start_voltage_monitoring=lambda: None,
        )
        screen._sync_istj_once = lambda: FullTestScreen._sync_istj_once(screen)
        screen._finish_recovered_relay_operation = lambda: FullTestScreen._finish_recovered_relay_operation(screen)
        previous_screen = STM32RelayController._active_screen
        STM32RelayController._active_screen = screen
        try:
            with patch.object(
                STM32RelayController, "sync",
                side_effect=lambda: events.append("ISTJ_SYNC") or True,
            ), patch.object(
                FullTestScreen, "_restore_relays_after_confirmed_sync",
                side_effect=lambda _self, status: events.append("RESTORE_PREVIOUS_RELAYS") or status == "SYNC_CONFIRMED",
            ):
                readiness = FullTestScreen._enable_ch3_and_sync_istj(screen)
                self.assertEqual(readiness, "SYNC_CONFIRMED")
                self.assertTrue(
                    FullTestScreen._restore_relays_after_confirmed_sync(screen, readiness)
                )

                def set_j13_on():
                    events.append("CURRENT_RELAY_ACK")
                    return True

                set_j13_on.__name__ = "set_j13_on"
                self.assertTrue(STM32RelayController.send_with_retry(set_j13_on))
        finally:
            STM32RelayController._active_screen = previous_screen

        self.assertEqual(events, [
            "CH3_STATE_0", "CH3_OCP_LIMIT", "CH3_OCP_ON", "CH3_ON", "CH3_STATE_1",
            "ISTJ_SYNC", "RESTORE_PREVIOUS_RELAYS", "CURRENT_RELAY_ACK",
            "CH1_OCP_LIMIT", "CH1_OCP_ON", "CH1_ON", "CH1_VERIFY",
        ])

    def test_relay_recovery_rearms_ch3_ocp_when_output_is_already_on(self):
        events = []

        class PSU:
            def write(self, command):
                events.append(command)

            def query(self, command):
                events.append(command)
                return "ON"

        screen = SimpleNamespace(
            abort_event=threading.Event(),
            _psu_transaction=lambda operation: operation(PSU()),
            log_signal=SimpleNamespace(emit=lambda *_args: None),
        )
        screen._sync_istj_once = lambda: events.append("ISTJ_SYNC") or "SYNC_CONFIRMED"

        self.assertEqual(FullTestScreen._enable_ch3_and_sync_istj(screen), "SYNC_CONFIRMED")
        self.assertEqual(events, [
            ":OUTP? CH3", "SOUR3:CURR:PROT 1.2", "SOUR3:CURR:PROT:STAT ON", "ISTJ_SYNC",
        ])

    def test_failed_sync_prevents_saved_relay_restore(self):
        events = []
        ch3_states = iter(("0", "1"))
        psu = SimpleNamespace(
            write=lambda command: events.append(command),
            query=lambda command: events.append(command) or next(ch3_states),
        )
        screen = SimpleNamespace(
            abort_event=threading.Event(),
            _psu_transaction=lambda operation: operation(psu),
            log_signal=SimpleNamespace(emit=lambda *args: None),
        )
        screen._sync_istj_once = lambda: FullTestScreen._sync_istj_once(screen)
        with patch.object(
            STM32RelayController, "sync",
            side_effect=lambda: events.append("ISTJ_SYNC") or False,
        ), patch.object(
            STM32RelayController, "_last_sync_rx_empty", False,
        ), patch.object(RelayStateTracker, "restore_all") as restore:
            readiness = FullTestScreen._enable_ch3_and_sync_istj(screen)
            self.assertEqual(readiness, "CONTROLLER_UNAVAILABLE")
            self.assertFalse(
                FullTestScreen._restore_relays_after_confirmed_sync(screen, readiness)
            )

        self.assertIn(":OUTP CH3,ON", events)
        self.assertLess(events.index(":OUTP CH3,ON"), events.index("ISTJ_SYNC"))
        self.assertNotIn("OUTP CH1,ON", events)
        restore.assert_not_called()

    def test_valid_psu_ch3_on_and_failed_sync_does_not_retry_relay(self):
        events = []

        class PSU:
            def query(self, command):
                events.append("PSU_QUERY:" + command)
                return {
                    "*IDN?": "RIGOL TECHNOLOGIES,DP832,TEST,1.0",
                    ":OUTP? CH3": "ON",
                }[command]

        screen = SimpleNamespace(
            abort_event=threading.Event(), _psu_ready_event=threading.Event(),
            psu_inst=PSU(), psu_owner=None, psu_lock=threading.RLock(),
            _psu_transaction=lambda operation: operation(screen.psu_inst),
            log_signal=SimpleNamespace(emit=lambda *args: None),
            _reconnect_in_progress=True, _reconnect_deadline=999999999.0,
            _psu_reconnect_thread=None, _psu_error_handled=True,
            _relay_recovery_snapshot_required=False,
        )
        screen._inspect_authoritative_psu_for_relay_recovery = (
            lambda: FullTestScreen._inspect_authoritative_psu_for_relay_recovery(screen)
        )
        screen._sync_istj_once = lambda **kwargs: FullTestScreen._sync_istj_once(screen, **kwargs)
        with patch.object(
            STM32RelayController, "sync",
            side_effect=lambda: events.append("ISTJ_SYNC") or False,
        ), patch.object(
            FullTestScreen, "_recover_istj_sync_before_popup",
            return_value="CONTROLLER_UNAVAILABLE",
        ), patch.object(
            FullTestScreen, "_restore_relays_after_confirmed_sync",
        ) as restore, patch.object(
            FullTestScreen, "_background_reconnect",
        ) as reconnect:
            choice = FullTestScreen._recover_relay_failure(screen, "set_s35_on")

        self.assertEqual(choice, "prompt")
        self.assertTrue(screen._psu_ready_event.is_set())
        self.assertFalse(screen._reconnect_in_progress)
        self.assertEqual(events, [
            "PSU_QUERY:*IDN?", "PSU_QUERY::OUTP? CH3", "ISTJ_SYNC",
        ])
        restore.assert_not_called()
        reconnect.assert_not_called()

    def test_sync_no_port_clears_stale_empty_response_marker(self):
        controller = STM32RelayController
        with patch.object(controller, "_default_state_conn", None), \
             patch.object(controller, "_cached_port", None), \
             patch.object(controller, "_get_stm32_ports", return_value=[]), \
             patch.object(controller, "_last_sync_rx_empty", True):
            self.assertFalse(controller.sync())
            self.assertFalse(controller._last_sync_rx_empty)

    def test_istj_textual_com_description_is_discovered(self):
        port = SimpleNamespace(device="COM41", description="ISTJ USB Controller", vid=None)
        with patch("core.stm32_commands.serial.tools.list_ports.comports", return_value=[port]):
            self.assertEqual(STM32RelayController._get_stm32_ports(), [port])

    def test_retry_recovery_accepts_sync_response_before_publishing_ready_session(self):
        controller = STM32RelayController
        old_registry = controller._session_registry
        registry = InstrumentRegistry()
        controller.register_session_registry(registry)

        class FakeSerial:
            def __init__(self, port, *args, **kwargs):
                self.port = port
                self.is_open = True
                self.writes = []

            def reset_input_buffer(self):
                pass

            def write(self, data):
                self.writes.append(bytes(data))

            def close(self):
                self.is_open = False

        opened = []
        def make_serial(*args, **kwargs):
            handle = FakeSerial(*args, **kwargs)
            opened.append(handle)
            return handle

        abort_event = threading.Event()
        try:
            with patch.object(controller, "_default_state_conn", None), \
             patch.object(controller, "_cached_port", None), \
             patch.object(controller, "_get_stm32_ports", return_value=[SimpleNamespace(device="COM31")]), \
             patch("core.stm32_commands.serial.Serial", side_effect=make_serial), \
             patch.object(controller, "_read_exact_frame", return_value=
                 bytes((0x02, 0x35, 0x02, 0xFF, 0x01, 0xF3, 0x03, 0x0D))) as read_frame, \
             patch("core.stm32_commands.time.sleep"):
                result = controller.recover_and_sync_once(
                    screen=None, abort_event=abort_event,
                )
                self.assertEqual(result, "SYNC_CONFIRMED")
                expected_frames = [
                    bytes((0x02, 0x35, 0x02, 0xFF, 0x00, 0x98, 0x03, 0x0D)),
                ]
                self.assertEqual(len(opened), 1)
                self.assertEqual(opened[0].writes, expected_frames)
                read_frame.assert_called_once_with(opened[0], 8)
                session = registry.get("istj")
                self.assertTrue(session.connected)
                self.assertIs(session.handle, opened[0])
                self.assertIs(controller._default_state_conn, opened[0])
                self.assertEqual(controller._cached_port, "COM31")
        finally:
            controller.register_session_registry(old_registry)

    def test_istj_retry_helper_does_not_sync_or_restore_after_abort(self):
        screen = SimpleNamespace(
            abort_event=threading.Event(), _relay_recovery_snapshot_required=True,
        )
        screen.abort_event.set()
        screen._sync_istj_once = lambda **kwargs: self.fail("SYNC must not run after Abort")
        screen._complete_relay_snapshot_recovery = lambda *args, **kwargs: self.fail(
            "Relay restore must not run after Abort"
        )
        self.assertEqual(FullTestScreen._recover_istj_after_retry(screen, "set_s32_on"), "abort")

    def test_serial_popup_abort_callback_sets_abort_before_recovery_returns(self):
        from PyQt5.QtWidgets import QDialog
        screen = SimpleNamespace(
            abort_event=threading.Event(), _psu_ready_event=threading.Event(),
            _relay_error_active=False, _skip_relay_reset_on_abort=False,
            _queue_popup=lambda *args, **kwargs: kwargs["callback"](QDialog.Rejected, None),
        )
        screen._psu_ready_event.set()
        previous = STM32RelayController._active_screen
        STM32RelayController._active_screen = screen
        try:
            result = STM32RelayController._handle_relay_command_failure()
        finally:
            STM32RelayController._active_screen = previous
        self.assertEqual(result, "abort")
        self.assertTrue(screen.abort_event.is_set())
        self.assertEqual(screen._abort_source, "Relay Communication popup Abort")

    def test_serial_popup_retry_callback_does_not_set_abort(self):
        from PyQt5.QtWidgets import QDialog
        screen = SimpleNamespace(
            abort_event=threading.Event(), _psu_ready_event=threading.Event(),
            _relay_error_active=False, _skip_relay_reset_on_abort=False,
            _queue_popup=lambda *args, **kwargs: kwargs["callback"](QDialog.Accepted, None),
        )
        screen._psu_ready_event.set()
        previous = STM32RelayController._active_screen
        STM32RelayController._active_screen = screen
        try:
            result = STM32RelayController._handle_relay_command_failure()
        finally:
            STM32RelayController._active_screen = previous
        self.assertEqual(result, "retry")
        self.assertFalse(screen.abort_event.is_set())

    def test_failed_serial_retry_returns_failure_without_reconnecting_psu(self):
        sync_calls = []
        screen = SimpleNamespace(
            abort_event=threading.Event(), _relay_recovery_snapshot_required=False,
            _relay_recovery_resume_pending=False,
        )
        screen._sync_istj_once = lambda recover_connection=False: (
            sync_calls.append(recover_connection) or
            ("CONTROLLER_UNAVAILABLE" if len(sync_calls) == 1 else "SYNC_CONFIRMED")
        )
        with patch.object(
            FullTestScreen, "_start_psu_reconnect_once",
            side_effect=AssertionError("ISTJ recovery must not reconnect the PSU"),
        ):
            choice = FullTestScreen._recover_istj_after_retry(screen, "set_s32_on")
        self.assertEqual(choice, "failed")
        self.assertEqual(sync_calls, [True])

    def test_relay_com_failure_with_healthy_psu_uses_serial_popup_not_psu_reconnect(self):
        calls = []
        psu = SimpleNamespace(query=lambda command: calls.append(command) or {
            "*IDN?": "RIGOL TECHNOLOGIES,DP832,TEST,1.0",
            ":OUTP? CH3": "ON",
        }[command])
        screen = SimpleNamespace(
            abort_event=threading.Event(), _psu_ready_event=threading.Event(),
            psu_inst=psu, psu_owner=None, psu_lock=threading.RLock(),
            _psu_transaction=lambda operation: operation(psu),
            _reconnect_in_progress=False, _psu_error_handled=False,
            _relay_error_active=False, _skip_relay_reset_on_abort=False,
            _relay_recovery_resume_pending=False,
            _relay_recovery_snapshot_required=False,
            _start_psu_reconnect_once=lambda **kwargs: self.fail("PSU reconnect must not start"),
            _background_reconnect=lambda *args, **kwargs: self.fail("PSU reconnect must not run"),
        )
        screen._psu_ready_event.set()
        screen._inspect_authoritative_psu_for_relay_recovery = (
            lambda: FullTestScreen._inspect_authoritative_psu_for_relay_recovery(screen)
        )
        screen._recover_relay_failure = lambda name: FullTestScreen._recover_relay_failure(screen, name)
        screen._sync_istj_once = lambda **kwargs: FullTestScreen._sync_istj_once(screen, **kwargs)
        operation_order = []
        screen._recover_istj_after_retry = lambda _name: operation_order.append("ISTJ_RECOVERY") or "retry"
        attempts = {"count": 0}

        def relay_command():
            attempts["count"] += 1
            if attempts["count"] > 3:
                operation_order.append("INTERRUPTED_RELAY_RETRY")
            return attempts["count"] > 3

        relay_command.__name__ = "set_s35_on"
        previous = STM32RelayController._active_screen
        STM32RelayController._active_screen = screen
        try:
            with patch.object(STM32RelayController, "sync", return_value=False), \
                 patch.object(STM32RelayController, "_last_sync_rx_empty", False), \
                 patch.object(STM32RelayController, "_handle_relay_command_failure", return_value="retry") as popup:
                self.assertTrue(STM32RelayController.send_with_retry(relay_command))
        finally:
            STM32RelayController._active_screen = previous

        popup.assert_not_called()
        self.assertEqual(attempts["count"], 4)
        self.assertEqual(operation_order, ["ISTJ_RECOVERY", "INTERRUPTED_RELAY_RETRY"])
        self.assertEqual(calls, ["*IDN?", ":OUTP? CH3"])
        self.assertFalse(screen.abort_event.is_set())

    def test_auto_serial_retry_failure_shows_existing_popup_then_operator_retry(self):
        calls = []
        psu = SimpleNamespace(query=lambda command: calls.append(command) or {
            "*IDN?": "RIGOL TECHNOLOGIES,DP832,TEST,1.0",
            ":OUTP? CH3": "ON",
        }[command])
        screen = SimpleNamespace(
            abort_event=threading.Event(), _psu_ready_event=threading.Event(),
            psu_inst=psu, psu_owner=None, psu_lock=threading.RLock(),
            _psu_transaction=lambda operation: operation(psu),
            _reconnect_in_progress=False, _psu_error_handled=False,
            _relay_error_active=False, _skip_relay_reset_on_abort=False,
            _relay_recovery_resume_pending=False,
            _relay_recovery_snapshot_required=False,
            _start_psu_reconnect_once=lambda **kwargs: self.fail("PSU reconnect must not start"),
        )
        screen._psu_ready_event.set()
        screen._inspect_authoritative_psu_for_relay_recovery = (
            lambda: FullTestScreen._inspect_authoritative_psu_for_relay_recovery(screen)
        )
        screen._sync_istj_once = lambda **kwargs: "CONTROLLER_UNAVAILABLE"
        screen._recover_relay_failure = lambda name: FullTestScreen._recover_relay_failure(screen, name)
        recovery_results = iter(("failed", "retry"))
        recovery_calls = []
        screen._recover_istj_after_retry = lambda name: (
            recovery_calls.append(name) or next(recovery_results)
        )
        relay_attempts = []
        def relay_command():
            relay_attempts.append("relay")
            return len(relay_attempts) > 3
        relay_command.__name__ = "set_s35_on"
        previous = STM32RelayController._active_screen
        STM32RelayController._active_screen = screen
        try:
            with patch.object(STM32RelayController, "sync", return_value=False), \
                 patch.object(STM32RelayController, "_last_sync_rx_empty", False), \
                 patch.object(STM32RelayController, "_handle_relay_command_failure", return_value="retry") as popup:
                self.assertTrue(STM32RelayController.send_with_retry(relay_command))
        finally:
            STM32RelayController._active_screen = previous
        popup.assert_called_once()
        self.assertEqual(recovery_calls, ["set_s35_on", "set_s35_on"])
        self.assertEqual(len(relay_attempts), 4)
        self.assertEqual(calls, ["*IDN?", ":OUTP? CH3"])

    def test_retry_popup_reconnects_syncs_and_retries_interrupted_relay_without_abort(self):
        from PyQt5.QtWidgets import QDialog
        controller = STM32RelayController
        old_registry = controller._session_registry
        registry = InstrumentRegistry()
        controller.register_session_registry(registry)

        class FakeSerial:
            def __init__(self, port, *args, **kwargs):
                self.port = port
                self.is_open = True
                self.writes = []

            def reset_input_buffer(self):
                pass

            def write(self, data):
                self.writes.append(bytes(data))

            def close(self):
                self.is_open = False

        opened = []
        def make_serial(*args, **kwargs):
            handle = FakeSerial(*args, **kwargs)
            opened.append(handle)
            return handle

        psu = SimpleNamespace(query=lambda command: {
            "*IDN?": "RIGOL TECHNOLOGIES,DP832,TEST,1.0",
            ":OUTP? CH3": "ON",
        }[command])
        screen = SimpleNamespace(
            abort_event=threading.Event(), _abort_source=None,
            _psu_ready_event=threading.Event(), _relay_ready_event=threading.Event(),
            _relay_error_active=False, _skip_relay_reset_on_abort=False,
            _relay_recovery_snapshot_required=False,
            _relay_recovery_resume_pending=False,
            psu_inst=psu, psu_owner=None, psu_lock=threading.RLock(),
            _psu_transaction=lambda operation: operation(psu),
            _start_psu_reconnect_once=lambda **kwargs: self.fail(
                "ISTJ recovery must not reconnect the PSU"
            ),
        )
        screen._relay_ready_event.set()
        # Model the PSU reconnect worker still owning the PSU-ready gate while
        # it handles the serial Retry popup.
        screen._inspect_authoritative_psu_for_relay_recovery = (
            lambda: FullTestScreen._inspect_authoritative_psu_for_relay_recovery(screen)
        )
        screen._recover_relay_failure = lambda name: FullTestScreen._recover_relay_failure(screen, name)
        screen._sync_istj_once = lambda recover_connection=False: FullTestScreen._sync_istj_once(
            screen, recover_connection=recover_connection,
        )
        screen._recover_istj_after_retry = lambda name: FullTestScreen._recover_istj_after_retry(screen, name)
        screen._queue_popup = lambda *args, **kwargs: kwargs["callback"](QDialog.Accepted, None)

        command_calls = []
        def interrupted_relay():
            command_calls.append("set_s35_on")
            return len(command_calls) > 3
        interrupted_relay.__name__ = "set_s35_on"

        previous_screen = controller._active_screen
        controller._active_screen = screen
        try:
            with patch.object(controller, "_session_registry", registry), \
                 patch.object(controller, "_default_state_conn", None), \
                 patch.object(controller, "_cached_port", None), \
                 patch.object(controller, "sync", return_value=False), \
                 patch.object(controller, "_last_sync_rx_empty", False), \
                 patch.object(controller, "_get_stm32_ports", side_effect=[[], [SimpleNamespace(device="COM31")]]), \
                 patch("core.stm32_commands.serial.Serial", side_effect=make_serial), \
                 patch.object(controller, "_read_exact_frame", side_effect=[
                     bytes((0x02, 0x35, 0x02, 0xFF, 0x01, 0xF3, 0x03, 0x0D)),
                 ]) as read_frame, \
                 patch("core.stm32_commands.time.sleep"):
                result = controller.send_with_retry(interrupted_relay)
                self.assertTrue(result)
                self.assertFalse(screen.abort_event.is_set())
                self.assertFalse(screen._psu_ready_event.is_set())
                self.assertEqual(len(opened), 1)
                expected_frames = [
                    bytes((0x02, 0x35, 0x02, 0xFF, 0x00, 0x98, 0x03, 0x0D)),
                ]
                self.assertEqual(opened[0].writes, expected_frames)
                self.assertEqual(read_frame.call_count, 1)
                self.assertIs(registry.get("istj").handle, opened[0])
                self.assertEqual(command_calls, ["set_s35_on"] * 4)
                self.assertTrue(screen._relay_ready_event.is_set())
        finally:
            controller._active_screen = previous_screen
            controller.register_session_registry(old_registry)

    def test_initial_istj_failure_automatically_retries_full_saved_relay_path(self):
        controller = STM32RelayController
        old_registry = controller._session_registry
        registry = InstrumentRegistry()

        class FakeSerial:
            def __init__(self, port, *args, **kwargs):
                self.port = port
                self.is_open = True
                self.writes = []
                self.published_before_sync = False

            def reset_input_buffer(self):
                pass

            def write(self, data):
                frame = bytes(data)
                if frame[3] == 0xFF:
                    session = registry.get("istj")
                    self.published_before_sync = (
                        session.connected and session.handle is self
                        and controller._default_state_conn is self
                        and controller._cached_port == self.port
                    )
                    if not self.published_before_sync:
                        raise AssertionError("ISTJ session was not published before SYNC")
                self.writes.append(frame)

            def close(self):
                self.is_open = False

        opened = []
        def make_serial(*args, **kwargs):
            handle = FakeSerial(*args, **kwargs)
            opened.append(handle)
            return handle

        def read_ack(handle, _expected_length=8):
            tx = handle.writes[-1]
            if tx[3] == 0xFF:
                body = [0x02, 0x35, 0x02, 0xFF, 0x01, 0x03, 0x0D]
                body.insert(5, controller.crc8(body))
                return bytes(body)
            body = [0x02, 0x07, 0x02, tx[3], tx[4], 0x03, 0x0D]
            body.insert(5, controller.crc8(body))
            return bytes(body)

        log = SimpleNamespace(emit=lambda *args: None)
        screen = SimpleNamespace(
            abort_event=threading.Event(), _abort_source=None,
            _relay_recovery_snapshot_required=True,
            _relay_recovery_resume_pending=False,
            _relay_recovery_pending_current_command=False,
            _psu_ready_event=threading.Event(), _relay_ready_event=threading.Event(),
            log_signal=log,
            _start_psu_reconnect_once=lambda **kwargs: self.fail(
                "ISTJ-only recovery must not reconnect the PSU"
            ),
        )
        screen._sync_istj_once = lambda recover_connection=False: FullTestScreen._sync_istj_once(
            screen, recover_connection=recover_connection,
        )
        screen._finish_recovered_relay_operation = lambda: events.append("FINALIZE_CURRENT") or True
        events = []

        saved_commands = (
            "set_j13_on", "set_j14_off", "set_j15_on", "set_j27_on",
            "set_s24_off", "set_s25_on", "set_s30_on",
        )
        for name in saved_commands:
            original_command = getattr(controller, name)
            def tracked_command(original=original_command, command_name=name):
                events.append(command_name)
                return original()
            tracked_command.__name__ = name
            RelayStateTracker.record(name, tracked_command)
        previous_screen = controller._active_screen
        controller._active_screen = screen
        old_conn, old_port = controller._default_state_conn, controller._cached_port
        controller.register_session_registry(registry)
        try:
            with patch.object(controller, "_default_state_conn", None), \
                 patch.object(controller, "_cached_port", None), \
                 patch.object(controller, "sync", return_value=False), \
                 patch.object(controller, "_last_sync_rx_empty", False), \
             patch.object(controller, "ISTJ_READINESS_POLL_INTERVAL", 0.001), \
             patch.object(controller, "ISTJ_READINESS_TIMEOUT", 0.5), \
             patch.object(controller, "_get_stm32_ports", side_effect=[
                 [], [], [SimpleNamespace(device="COM12")],
             ]), \
                 patch("core.stm32_commands.serial.Serial", side_effect=make_serial), \
                 patch.object(controller, "_read_exact_frame", side_effect=read_ack) as read_frame, \
                 patch.object(controller, "_handle_relay_command_failure") as popup, \
                 patch("core.stm32_commands.time.sleep"), \
                 patch("core.relay_state_tracker.time.sleep"):
                readiness = FullTestScreen._recover_istj_sync_before_popup(
                    screen, "CONTROLLER_UNAVAILABLE",
                )
                self.assertEqual(readiness, "SYNC_CONFIRMED")
                self.assertFalse(screen.abort_event.is_set())
                self.assertEqual(len(opened), 1)
                expected_sync = bytes((0x02, 0x35, 0x02, 0xFF, 0x00, 0x98, 0x03, 0x0D))
                self.assertEqual(opened[0].writes, [expected_sync])
                self.assertEqual(opened[0].port, "COM12")
                self.assertTrue(opened[0].published_before_sync)
                self.assertEqual(registry.get("istj").handle, opened[0])
                self.assertEqual(controller._cached_port, "COM12")
                self.assertEqual(read_frame.call_count, 1)
                popup.assert_not_called()

                self.assertTrue(
                    FullTestScreen._restore_relays_after_confirmed_sync(screen, readiness)
                )
                screen._relay_recovery_pending_current_command = True
                screen._relay_recovery_resume_pending = True
                def interrupted_relay():
                    events.append("set_s32_on")
                    return controller.set_s32_on()
                interrupted_relay.__name__ = "set_s32_on"
                resume_output = io.StringIO()
                with redirect_stdout(resume_output):
                    self.assertTrue(controller.send_with_retry(interrupted_relay))
                resume_lines = [
                    line for line in resume_output.getvalue().splitlines()
                    if line.startswith("[RELAY RECOVERY] Full Test resumed")
                ]
                self.assertEqual(len(resume_lines), 1)
                self.assertFalse(screen._relay_recovery_resume_pending)
                self.assertEqual(events, [*saved_commands, "set_s32_on", "FINALIZE_CURRENT"])
                self.assertEqual(
                    sum(1 for frame in opened[0].writes if frame[3] == 0xFF), 1,
                )
                self.assertEqual(len(opened[0].writes), 1 + len(saved_commands) + 1)
        finally:
            controller._active_screen = previous_screen
            controller.register_session_registry(old_registry)
            controller._default_state_conn = old_conn
            controller._cached_port = old_port

    def test_immediately_available_istj_valid_sync_ack_has_no_readiness_delay(self):
        controller = STM32RelayController
        old_registry = controller._session_registry
        registry = InstrumentRegistry()

        class FakeSerial:
            def __init__(self, port, *args, **kwargs):
                self.port, self.is_open = port, True
                self.writes = []
            def reset_input_buffer(self):
                pass
            def write(self, data):
                self.writes.append(bytes(data))
            def close(self):
                self.is_open = False

        controller.register_session_registry(registry)
        try:
            with patch.object(controller, "_default_state_conn", None), \
                 patch.object(controller, "_cached_port", None), \
                 patch.object(controller, "ISTJ_READINESS_TIMEOUT", 0.5), \
                 patch.object(controller, "_get_stm32_ports", return_value=[SimpleNamespace(device="COM32")]), \
                 patch("core.stm32_commands.serial.Serial", FakeSerial), \
                 patch.object(controller, "_read_exact_frame", side_effect=[
                     bytes((0x02, 0x35, 0x02, 0xFF, 0x01, 0xF3, 0x03, 0x0D)),
                 ]), \
                 patch("core.stm32_commands.time.sleep") as sleep:
                self.assertEqual(controller.recover_and_sync_once(
                    abort_event=threading.Event(),
                ), "SYNC_CONFIRMED")
                sleep.assert_not_called()
        finally:
            controller.register_session_registry(old_registry)

    def test_istj_readiness_poll_aborts_before_next_discovery(self):
        controller = STM32RelayController
        calls = []
        abort_event = threading.Event()
        def discover():
            calls.append("scan")
            abort_event.set()
            return []
        with patch.object(controller, "ISTJ_READINESS_TIMEOUT", 1.0), \
             patch.object(controller, "ISTJ_READINESS_POLL_INTERVAL", 0.001), \
             patch.object(controller, "_get_stm32_ports", side_effect=discover), \
             patch("core.stm32_commands.serial.Serial") as serial_open:
            self.assertEqual(controller.recover_and_sync_once(abort_event=abort_event), "ABORTED")
        self.assertEqual(calls, ["scan"])
        serial_open.assert_not_called()

    def test_concurrent_istj_recovery_does_not_start_competing_operation(self):
        controller = STM32RelayController
        entered = threading.Event()
        release = threading.Event()
        recovery_calls = []

        def hold_recovery(**_kwargs):
            recovery_calls.append("active")
            entered.set()
            release.wait(1.0)
            return "SYNC_CONFIRMED"

        results = []
        with patch.object(controller, "_recover_and_sync_polling", side_effect=hold_recovery):
            active = threading.Thread(
                target=lambda: results.append(controller.recover_and_sync_once(
                    readiness_timeout=1.0, poll_interval=0.01,
                )),
                daemon=True,
            )
            active.start()
            self.assertTrue(entered.wait(1.0))
            second = controller.recover_and_sync_once(
                readiness_timeout=0.01, poll_interval=0.005,
            )
            release.set()
            active.join(1.0)
        self.assertFalse(active.is_alive())
        self.assertEqual(second, "CONTROLLER_UNAVAILABLE")
        self.assertEqual(results, ["SYNC_CONFIRMED"])
        self.assertEqual(recovery_calls, ["active"])

    def test_automatic_istj_failure_shows_popup_then_retry_uses_same_recovery(self):
        screen = SimpleNamespace(abort_event=threading.Event(), _abort_source=None)
        recovery_calls = []
        results = iter(("CONTROLLER_UNAVAILABLE", "SYNC_CONFIRMED"))
        screen._sync_istj_once = lambda recover_connection=False: (
            recovery_calls.append(recover_connection) or next(results)
        )
        with patch.object(
            STM32RelayController, "_handle_relay_command_failure", return_value="retry",
        ) as popup:
            readiness = FullTestScreen._recover_istj_sync_before_popup(
                screen, "CONTROLLER_UNAVAILABLE",
            )
        self.assertEqual(readiness, "SYNC_CONFIRMED")
        self.assertEqual(recovery_calls, [True, True])
        popup.assert_called_once()
        self.assertFalse(screen.abort_event.is_set())

    def test_abort_during_automatic_istj_recovery_prevents_popup_and_restore(self):
        screen = SimpleNamespace(abort_event=threading.Event(), _abort_source="operator abort action")
        def abort_during_sync(recover_connection=False):
            self.assertTrue(recover_connection)
            screen.abort_event.set()
            return "ABORTED"
        screen._sync_istj_once = abort_during_sync
        with patch.object(
            STM32RelayController, "_handle_relay_command_failure",
        ) as popup, patch.object(
            FullTestScreen, "_restore_relays_after_confirmed_sync",
        ) as restore:
            readiness = FullTestScreen._recover_istj_sync_before_popup(
                screen, "CONTROLLER_UNAVAILABLE",
            )
        self.assertEqual(readiness, "ABORTED")
        self.assertTrue(screen.abort_event.is_set())
        popup.assert_not_called()
        restore.assert_not_called()

    def test_psu_failure_classification_ignores_flags_when_live_session_answers(self):
        psu = SimpleNamespace(query=lambda command: "RIGOL TECHNOLOGIES,DP832,TEST,1.0")
        screen = SimpleNamespace(
            _psu_error_handled=True,
            _psu_ready_event=threading.Event(),
            psu_inst=psu,
            psu_lock=threading.RLock(),
        )
        self.assertFalse(STM32RelayController._psu_seems_down(screen))

    def test_invalid_psu_session_starts_one_existing_recovery_worker(self):
        events = []
        screen = SimpleNamespace(
            abort_event=threading.Event(), _psu_ready_event=threading.Event(),
            _reconnect_in_progress=False, _psu_error_handled=False,
            _relay_recovery_pending_current_command=False,
        )
        screen._inspect_authoritative_psu_for_relay_recovery = lambda: (False, None)
        screen._start_psu_reconnect_once = lambda **kwargs: FullTestScreen._start_psu_reconnect_once(screen, **kwargs)

        def reconnect():
            events.append("PSU_RECONNECT")
            screen._relay_recovery_pending_current_command = True
            screen._psu_ready_event.set()

        screen._background_reconnect = reconnect

        class InlineThread:
            def __init__(self, target, **kwargs):
                self.target = target
                self.kwargs = kwargs

            def start(self):
                self.target()

        with patch("screens.full_test_screen.threading.Thread", InlineThread):
            choice = FullTestScreen._recover_relay_failure(screen, "set_s35_on")

        self.assertEqual(choice, "retry")
        self.assertEqual(events, ["PSU_RECONNECT"])

    def test_ch1_intentional_off_after_snapshot_prevents_recovery_turn_on(self):
        writes = []
        screen = SimpleNamespace(
            _relay_recovery_pending_current_command=True,
            _pending_ch1_restore_after_relay=True,
            _pending_ch1_intent_version=4,
            _ch1_intent_version=5,
            abort_event=threading.Event(),
            log_signal=SimpleNamespace(emit=lambda *args: None),
        )
        screen._psu_transaction = lambda operation: operation(
            SimpleNamespace(write=writes.append, query=lambda command: "1")
        )
        self.assertTrue(FullTestScreen._finish_recovered_relay_operation(screen))
        self.assertNotIn(":OUTP CH1,ON", writes)
        self.assertFalse(screen._relay_recovery_pending_current_command)

    def test_concurrent_state_update_does_not_mutate_in_progress_snapshot(self):
        RelayStateTracker.record("set_j13_on", STM32RelayController.set_j13_on)
        sent = []

        def send(fn):
            sent.append(fn.__name__)
            if len(sent) == 1:
                thread = threading.Thread(
                    target=RelayStateTracker.record,
                    args=("set_j13_off", STM32RelayController.set_j13_off),
                )
                thread.start()
                thread.join()
            return True

        with patch.object(STM32RelayController, "wait_until_ready", return_value="SYNC_CONFIRMED"), \
             patch.object(STM32RelayController, "send_with_retry", side_effect=send):
            self.assertTrue(RelayStateTracker.restore_all(delay=0))
            self.assertEqual(sent, ["set_j13_on"])
            sent.clear()
            self.assertTrue(RelayStateTracker.restore_all(delay=0))
        self.assertEqual(sent, ["set_j13_off"])


if __name__ == "__main__":
    unittest.main()
