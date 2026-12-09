from __future__ import annotations

import threading
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import MethodType, SimpleNamespace
from unittest.mock import patch

from core.relay_state_tracker import RelayStateTracker
from core.stm32_commands import STM32RelayController
from screens import single_test_interface
from screens.single_test_interface import SingleTestScreen


class SingleTestRelayRecoveryIntegrationTests(unittest.TestCase):
    def _screen(self, psu):
        screen = SimpleNamespace(
            abort_event=threading.Event(),
            _psu_ready_event=threading.Event(),
            _relay_ready_event=threading.Event(),
            psu_inst=psu,
            psu_owner=None,
            psu_lock=threading.RLock(),
            _psu_transaction=lambda operation: operation(screen.psu_inst),
            log_signal=SimpleNamespace(emit=lambda *args: None),
            _reconnect_in_progress=False,
            _psu_error_handled=False,
            _reconnect_deadline=None,
            _psu_reconnect_thread=None,
            _relay_error_active=False,
            _skip_relay_reset_on_abort=False,
            _relay_recovery_pending_current_command=False,
            _relay_recovery_resume_pending=False,
            _relay_recovery_snapshot_required=False,
            _ch1_output_enabled=False,
            _ch1_intent_version=0,
            _pending_ch1_restore_after_relay=False,
            _pending_ch1_intent_version=None,
            _abort_source=None,
        )
        screen._psu_ready_event.set()
        screen._relay_ready_event.set()
        for name in (
            "_start_psu_reconnect_once",
            "_inspect_authoritative_psu_for_relay_recovery",
            "_sync_istj_once",
            "_enable_ch3_and_sync_istj",
            "_recover_istj_sync_before_popup",
            "_recover_relay_failure",
            "_recover_istj_after_retry",
            "_complete_relay_snapshot_recovery",
            "_restore_relays_after_confirmed_sync",
            "_finish_recovered_relay_operation",
            "_background_reconnect_exclusive",
        ):
            setattr(screen, name, MethodType(getattr(SingleTestScreen, name), screen))
        return screen

    def test_healthy_psu_ch3_on_uses_serial_recovery_and_retries_only_interrupted_relay(self):
        events = []

        class PSU:
            def query(self, command):
                events.append(command)
                return {
                    "*IDN?": "RIGOL TECHNOLOGIES,DP832,TEST,1.0",
                    ":OUTP? CH3": "ON",
                }[command]

        screen = self._screen(PSU())
        attempts = []
        def relay_command():
            attempts.append("relay")
            return len(attempts) > 3
        relay_command.__name__ = "set_s35_on"
        previous = STM32RelayController._active_screen
        STM32RelayController._active_screen = screen
        try:
            with patch.object(STM32RelayController, "sync", return_value=False), \
                 patch.object(STM32RelayController, "_last_sync_rx_empty", False), \
                 patch.object(STM32RelayController, "recover_and_sync_once", return_value="SYNC_CONFIRMED") as recover, \
                 patch.object(STM32RelayController, "_handle_relay_command_failure", side_effect=AssertionError("automatic recovery should succeed")):
                self.assertTrue(STM32RelayController.send_with_retry(relay_command))
        finally:
            STM32RelayController._active_screen = previous

        self.assertEqual(attempts, ["relay"] * 4)
        recover.assert_called_once()
        self.assertEqual(events, ["*IDN?", ":OUTP? CH3"])
        self.assertFalse(screen.abort_event.is_set())

    def test_ch3_off_enables_and_verifies_then_restores_snapshot_before_retry(self):
        events = []

        class PSU:
            ch3 = "OFF"
            def query(self, command):
                events.append("Q:" + command)
                if command == "*IDN?":
                    return "RIGOL TECHNOLOGIES,DP832,TEST,1.0"
                return self.ch3
            def write(self, command):
                events.append("W:" + command)
                if command == ":OUTP CH3,ON":
                    self.ch3 = "ON"

        screen = self._screen(PSU())
        events.append("START")
        with patch.object(STM32RelayController, "sync", side_effect=lambda: events.append("SYNC") or True), \
             patch.object(RelayStateTracker, "restore_all", side_effect=lambda *a, **kw: events.append("RESTORE") or True) as restore:
            result = screen._recover_relay_failure("set_s32_on")

        self.assertEqual(result, "retry")
        self.assertLess(events.index("W:SOUR3:CURR:PROT 1.2"),
                        events.index("W:SOUR3:CURR:PROT:STAT ON"))
        self.assertLess(events.index("W:SOUR3:CURR:PROT:STAT ON"),
                        events.index("W::OUTP CH3,ON"))
        self.assertLess(events.index("W::OUTP CH3,ON"), events.index("SYNC"))
        self.assertLess(events.index("SYNC"), events.index("RESTORE"))
        restore.assert_called_once()
        self.assertTrue(screen._relay_recovery_pending_current_command)
        self.assertTrue(screen._relay_recovery_resume_pending)

    def test_ch3_already_on_rearms_ocp_before_istj_sync(self):
        events = []

        class PSU:
            def query(self, command):
                events.append("Q:" + command)
                return "ON"

            def write(self, command):
                events.append("W:" + command)

        screen = self._screen(PSU())
        with patch.object(STM32RelayController, "sync", side_effect=lambda: events.append("SYNC") or True):
            self.assertEqual(screen._enable_ch3_and_sync_istj(), "SYNC_CONFIRMED")
        self.assertEqual(events, [
            "Q::OUTP? CH3", "W:SOUR3:CURR:PROT 1.2",
            "W:SOUR3:CURR:PROT:STAT ON", "SYNC",
        ])

    def test_invalid_psu_starts_existing_single_reconnect_once(self):
        class PSU:
            def query(self, _command):
                raise OSError("VI_ERROR_IO")

        screen = self._screen(PSU())
        def recovered(owner, max_attempts=10, delay=5.0):
            owner._relay_recovery_pending_current_command = True
            owner._psu_ready_event.set()
            return object()
        start_calls = []
        screen._start_psu_reconnect_once = lambda **kwargs: (start_calls.append(kwargs), recovered(screen))[1]
        self.assertEqual(screen._recover_relay_failure("set_s32_on"), "retry")
        self.assertEqual(start_calls, [{"max_attempts": 5, "delay": 1.0}])

    def test_empty_sync_response_is_unavailable(self):
        screen = self._screen(None)
        with patch.object(STM32RelayController, "sync", return_value=False) as sync, \
             patch.object(STM32RelayController, "_last_sync_rx_empty", True), \
             patch.object(STM32RelayController, "recover_and_sync_once", side_effect=AssertionError("unexpected recovery")):
            self.assertEqual(screen._sync_istj_once(), "CONTROLLER_UNAVAILABLE")
        sync.assert_called_once()

    def test_abort_prevents_single_test_istj_recovery(self):
        screen = self._screen(None)
        screen.abort_event.set()
        with patch.object(STM32RelayController, "recover_and_sync_once", side_effect=AssertionError("SYNC after abort")):
            self.assertEqual(screen._recover_istj_after_retry("set_s32_on"), "abort")

    def test_intentional_ch1_off_after_snapshot_prevents_ch1_restore(self):
        screen = self._screen(None)
        screen._relay_recovery_pending_current_command = True
        screen._pending_ch1_restore_after_relay = True
        screen._pending_ch1_intent_version = 2
        screen._ch1_intent_version = 3
        operations = []
        screen._psu_transaction = lambda operation: operation(
            SimpleNamespace(write=lambda command: operations.append(command),
                             query=lambda command: "ON")
        )
        self.assertTrue(screen._finish_recovered_relay_operation())
        self.assertNotIn(":OUTP CH1,ON", operations)

    def test_single_test_ch1_off_intent_advances_generation(self):
        screen = self._screen(None)
        generation = screen._ch1_intent_version
        SingleTestScreen._mark_ch1_intentionally_off(screen)
        self.assertFalse(screen._ch1_output_enabled)
        self.assertEqual(screen._ch1_intent_version, generation + 1)

    def test_verified_single_test_ch1_enable_sets_saved_recovery_state(self):
        events = []
        instrument = SimpleNamespace(
            write=lambda command: events.append("W:" + command),
            query=lambda command: events.append("Q:" + command) or "ON",
        )
        screen = SimpleNamespace(
            _psu_transaction=lambda operation: operation(instrument),
            psu_inst=instrument, psu_lock=threading.RLock(),
            channel_ocp_limits={}, _ocp_tripped_channels=set(),
            log_signal=SimpleNamespace(emit=lambda *args: None),
        )
        screen.psu_send_command = lambda command: single_test_interface.run_screen_psu_command(screen, command)
        SingleTestScreen._configure_and_enable_psu_channel(screen, 1, 28.0, 2.6)
        self.assertTrue(screen._ch1_output_enabled)
        self.assertEqual(events[-1], "Q:OUTP? CH1")

    def test_ch1_on_is_restored_after_saved_relays_and_interrupted_relay_ack(self):
        events = []
        screen = self._screen(None)
        screen._ch1_output_enabled = True
        screen._ch1_intent_version = 7
        instrument = SimpleNamespace(
            write=lambda command: events.append("W:" + command),
            query=lambda command: events.append("Q:" + command) or "ON",
        )
        screen._psu_transaction = lambda operation: operation(instrument)
        screen.log_signal = SimpleNamespace(
            emit=lambda message, error=False: events.append("LOG:" + message)
        )
        original_screen = STM32RelayController._active_screen
        terminal = StringIO()
        command = lambda: events.append("INTERRUPTED_RELAY_ACK") or True
        command.__name__ = "set_s35_on"
        try:
            with patch.object(
                RelayStateTracker, "restore_all",
                side_effect=lambda *args, **kwargs: events.append("SAVED_RELAYS_ACKED") or True,
            ):
                with redirect_stdout(terminal):
                    self.assertEqual(
                        screen._complete_relay_snapshot_recovery("set_s35_on", "SYNC_CONFIRMED"),
                        "retry",
                    )
                    STM32RelayController._active_screen = screen
                    self.assertTrue(STM32RelayController.send_with_retry(command))
        finally:
            STM32RelayController._active_screen = original_screen

        self.assertLess(events.index("SAVED_RELAYS_ACKED"), events.index("INTERRUPTED_RELAY_ACK"))
        ack = events.index("INTERRUPTED_RELAY_ACK")
        ocp_limit = events.index("W:SOUR1:CURR:PROT 2.8")
        ocp_on = events.index("W:SOUR1:CURR:PROT:STAT ON")
        on = events.index("W::OUTP CH1,ON")
        readback = events.index("Q::OUTP? CH1")
        self.assertLess(ack, on)
        self.assertLess(ocp_limit, ocp_on)
        self.assertLess(ocp_on, on)
        self.assertLess(on, readback)
        self.assertFalse(screen._relay_recovery_resume_pending)
        self.assertTrue(screen._ch1_output_enabled)
        self.assertTrue(screen._finish_recovered_relay_operation())
        self.assertEqual(events.count("W::OUTP CH1,ON"), 1)
        terminal_lines = [
            line for line in terminal.getvalue().splitlines()
            if "[ST CH1 RECOVERY]" in line
        ]
        expected = [
            "Saved CH1 state: ON",
            "Saved intention version: 7",
            "Restoration stage entered; saved CH1 state: ON",
            "Saved intention version: 7",
            "Current intention version: 7",
            "Abort requested: false",
            "Decision: RESTORE_ON",
            "CH1 ON command started",
            "CH1 ON command completed",
            "CH1 readback: ON (ON)",
            "Restoration completed and verified",
        ]
        self.assertEqual([line.split("[ST CH1 RECOVERY] ", 1)[1] for line in terminal_lines], expected)
        self.assertTrue(all(line.startswith("[") and "] [ST CH1 RECOVERY]" in line for line in terminal_lines))
        self.assertFalse(any(event.startswith("LOG:[ST CH1 RECOVERY]") for event in events))

    def test_ch1_recovery_log_is_timestamped_flushed_and_not_sent_to_gui(self):
        gui_messages = []
        screen = SimpleNamespace(
            log_signal=SimpleNamespace(emit=lambda message, error: gui_messages.append((message, error)))
        )
        with patch("builtins.print") as terminal_print:
            single_test_interface._st_ch1_recovery_log("Restoration completed and verified")
        terminal_print.assert_called_once()
        args, kwargs = terminal_print.call_args
        self.assertRegex(args[0], r"^\[\d{2}:\d{2}:\d{2}\] \[ST CH1 RECOVERY\] Restoration completed and verified$")
        self.assertIs(kwargs.get("flush"), True)
        self.assertEqual(gui_messages, [])

    def test_ch1_off_snapshot_and_newer_off_intention_never_restore_on(self):
        for saved_on, version_changed in ((False, False), (True, True)):
            with self.subTest(saved_on=saved_on, version_changed=version_changed):
                screen = self._screen(None)
                screen._relay_recovery_pending_current_command = True
                screen._pending_ch1_restore_after_relay = saved_on
                screen._pending_ch1_intent_version = 2
                screen._ch1_intent_version = 3 if version_changed else 2
                writes = []
                screen._psu_transaction = lambda operation: operation(
                    SimpleNamespace(write=writes.append, query=lambda _command: "ON")
                )
                self.assertTrue(screen._finish_recovered_relay_operation())
                self.assertNotIn(":OUTP CH1,ON", writes)

    def test_ch1_restore_write_or_readback_failure_does_not_complete_recovery(self):
        for failure in ("write", "readback"):
            with self.subTest(failure=failure):
                screen = self._screen(None)
                screen._relay_recovery_pending_current_command = True
                screen._pending_ch1_restore_after_relay = True
                screen._pending_ch1_intent_version = 1
                screen._ch1_intent_version = 1
                events = []
                def write(command):
                    events.append(command)
                    if failure == "write" and command == ":OUTP CH1,ON":
                        raise OSError("CH1 ON failed")
                def query(command):
                    events.append(command)
                    return "OFF"
                screen._psu_transaction = lambda operation: operation(
                    SimpleNamespace(write=write, query=query)
                )
                self.assertFalse(screen._finish_recovered_relay_operation())
                self.assertTrue(screen.abort_event.is_set())
                self.assertFalse(screen._ch1_output_enabled)
                if failure == "write":
                    self.assertNotIn(":OUTP? CH1", events)
                else:
                    self.assertIn(":OUTP? CH1", events)

    def test_failed_ch1_readback_blocks_single_test_resume_after_relay_ack(self):
        screen = self._screen(None)
        screen._relay_recovery_pending_current_command = True
        screen._relay_recovery_resume_pending = True
        screen._pending_ch1_restore_after_relay = True
        screen._pending_ch1_intent_version = 1
        screen._ch1_intent_version = 1
        screen._psu_transaction = lambda operation: operation(
            SimpleNamespace(write=lambda _command: None, query=lambda _command: "OFF")
        )
        original_screen = STM32RelayController._active_screen
        command = lambda: True
        command.__name__ = "set_s35_on"
        output = StringIO()
        STM32RelayController._active_screen = screen
        try:
            with redirect_stdout(output):
                self.assertFalse(STM32RelayController.send_with_retry(command))
        finally:
            STM32RelayController._active_screen = original_screen
        self.assertTrue(screen.abort_event.is_set())
        self.assertTrue(screen._relay_recovery_resume_pending)
        self.assertNotIn("resumed relay=set_s35_on", output.getvalue())

    def test_abort_before_or_during_ch1_restore_prevents_resume_and_readback(self):
        for during in (False, True):
            with self.subTest(during=during):
                screen = self._screen(None)
                screen._relay_recovery_pending_current_command = True
                screen._pending_ch1_restore_after_relay = True
                screen._pending_ch1_intent_version = 1
                screen._ch1_intent_version = 1
                events = []
                if not during:
                    screen.abort_event.set()
                def write(command):
                    events.append(command)
                    if during and command == ":OUTP CH1,ON":
                        screen.abort_event.set()
                def query(command):
                    events.append(command)
                    return "ON"
                screen._psu_transaction = lambda operation: operation(
                    SimpleNamespace(write=write, query=query)
                )
                self.assertFalse(screen._finish_recovered_relay_operation())
                self.assertTrue(screen.abort_event.is_set())
                self.assertNotIn(":OUTP? CH1", events)

    def test_single_and_full_use_the_same_tracker_class_and_hook_boundary(self):
        from core.relay_hooks import install_relay_hooks, remove_relay_hooks
        from core.relay_state_tracker import RelayStateTracker as AuthoritativeTracker
        from screens.full_test_screen import RelayStateTracker as FullTracker
        self.assertIs(RelayStateTracker, AuthoritativeTracker)
        self.assertIs(RelayStateTracker, FullTracker)
        screen = self._screen(None)
        calls = []
        try:
            with patch.object(STM32RelayController, "send_with_retry",
                              new=classmethod(lambda cls, command, retries=3: calls.append(command.__name__) or True)):
                install_relay_hooks(screen)
                self.assertTrue(STM32RelayController.send_with_retry(STM32RelayController.set_s35_on))
                self.assertEqual(RelayStateTracker.snapshot().get("s35"), "ON")
                self.assertTrue(STM32RelayController.send_with_retry(STM32RelayController.set_s32_on))
                self.assertEqual(RelayStateTracker.snapshot().get("s32"), "ON")
                self.assertTrue(STM32RelayController.send_with_retry(STM32RelayController.set_s23_local))
                self.assertEqual(RelayStateTracker.snapshot().get("s23"), "LOCAL")
                self.assertTrue(STM32RelayController.send_with_retry(STM32RelayController.set_s31_600ohm))
                self.assertEqual(RelayStateTracker.snapshot().get("s31"), "600OHM")
                self.assertTrue(STM32RelayController.send_with_retry(STM32RelayController.set_s31_neutral))
                self.assertEqual(RelayStateTracker.snapshot().get("s31"), "NEUTRAL")
                self.assertTrue(STM32RelayController.send_with_retry(STM32RelayController.set_s32_off))
                self.assertEqual(RelayStateTracker.snapshot().get("s32"), "OFF")
        finally:
            remove_relay_hooks()

    def test_single_hook_does_not_record_unacknowledged_command(self):
        from core.relay_hooks import install_relay_hooks, remove_relay_hooks
        screen = self._screen(None)
        RelayStateTracker.clear()
        try:
            with patch.object(STM32RelayController, "send_with_retry",
                              new=classmethod(lambda cls, command, retries=3: False)):
                install_relay_hooks(screen)
                self.assertFalse(STM32RelayController.send_with_retry(STM32RelayController.set_s35_on))
                self.assertEqual(RelayStateTracker.snapshot(), {})
        finally:
            remove_relay_hooks()

    def test_microphone_sequence_tracks_s35_before_interrupted_s32_from_shared_snapshot(self):
        from core.relay_hooks import install_relay_hooks, remove_relay_hooks
        from tests import microphone_audio

        class InterruptedRelay(Exception):
            pass

        screen = self._screen(None)
        screen.log_signal = SimpleNamespace(emit=lambda *args: None)
        screen.check_abort = lambda: None
        screen.operator_event = SimpleNamespace(clear=lambda: None, wait=lambda: None)
        screen.show_popup_signal = SimpleNamespace(emit=lambda *args: None)
        screen.last_test_result = "PASS"
        screen.last_operator_response = "YES"
        RelayStateTracker.clear()

        def send(cls, command, retries=3):
            if command.__name__ == "set_s32_on":
                raise InterruptedRelay(command.__name__)
            return True

        try:
            with patch.object(STM32RelayController, "send_with_retry", new=classmethod(send)), \
                 patch.object(microphone_audio, "set_ch1_ch2_scale_10v"), \
                 patch.object(microphone_audio, "set_popup_title"), \
                 patch.object(microphone_audio, "read_apx_meter", return_value={"observation": "2", "result": "PASS"}), \
                 patch.object(microphone_audio, "write_excel"), \
                 patch.object(microphone_audio.time, "sleep"), \
                 patch.object(microphone_audio.QApplication, "processEvents"):
                install_relay_hooks(screen)
                with self.assertRaises(InterruptedRelay):
                    microphone_audio.run_norm(screen)
        finally:
            remove_relay_hooks()

        # The real sequence acknowledged S35, passed through its measurement
        # and operator pause, then failed before S32 could be acknowledged.
        self.assertEqual(RelayStateTracker.snapshot(), {"s35": "ON"})
        observed = []
        with patch.object(
            RelayStateTracker, "restore_all",
            side_effect=lambda owner, readiness_confirmed=False: (
                observed.append((owner, RelayStateTracker.snapshot().copy())) or True
            ),
        ):
            self.assertEqual(
                screen._complete_relay_snapshot_recovery("set_s32_on", "SYNC_CONFIRMED"),
                "retry",
            )
        self.assertEqual(observed, [(screen, {"s35": "ON"})])
        self.assertNotIn("s32", observed[0][1])


if __name__ == "__main__":
    unittest.main()
