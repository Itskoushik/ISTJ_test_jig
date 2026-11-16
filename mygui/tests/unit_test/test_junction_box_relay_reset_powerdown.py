"""Mock-only checks for the APx shutdown order around Junction Box resets."""

import threading
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

from psu.psu_helpers import ensure_psu_channel_off
from tests import box_init, jb_seq, jb_seq_s
from core.stm32_commands import STM32RelayController
from devices import apx_analyzer


class RelayResetPowerdownTests(unittest.TestCase):
    def test_configure_jb_reuses_live_application_and_reconnects_after_close(self):
        original_apx = apx_analyzer.apx
        screen = SimpleNamespace(
            log_signal=SimpleNamespace(emit=MagicMock()),
            operator_event=threading.Event(),
            show_popup_signal=SimpleNamespace(emit=MagicMock()),
        )
        try:
            live_session = MagicMock()
            live_session.Version.SoftwareVersion = "test"
            live_session.IsDemoMode = False
            apx_analyzer.apx = live_session
            with patch.object(apx_analyzer, "connect_apx") as connect, \
                 patch.object(apx_analyzer, "kill_apx") as kill:
                self.assertTrue(apx_analyzer.configure_apx_jb(screen))
            connect.assert_not_called()
            kill.assert_not_called()
            self.assertIs(apx_analyzer.get_apx(), live_session)

            apx_analyzer.apx = None
            fresh_session = MagicMock()
            fresh_session.Version.SoftwareVersion = "test"
            fresh_session.IsDemoMode = False
            with patch.object(apx_analyzer, "connect_apx", return_value=(True, fresh_session)) as connect, \
                 patch.object(apx_analyzer, "kill_apx") as kill:
                self.assertTrue(apx_analyzer.configure_apx_jb(screen))
            connect.assert_called_once_with(None)
            kill.assert_not_called()
            self.assertIs(apx_analyzer.get_apx(), fresh_session)
        finally:
            apx_analyzer.apx = original_apx

    def test_junction_box_stby_initialization_reconnects_before_generator_use(self):
        events = []
        screen = MagicMock()
        screen.psu_inst = MagicMock()
        screen.rm = object()
        with patch.object(box_init, "configure_apx_jb",
                          side_effect=lambda _screen: events.append("APX CONFIGURED") or True), \
             patch.object(box_init, "generator_control",
                          side_effect=lambda *_a, **_kw: events.append("GENERATOR CONFIG")), \
             patch.object(box_init.STM32RelayController, "send_with_retry", return_value=True), \
             patch.object(box_init.QApplication, "processEvents"), \
             patch.object(box_init.time, "sleep"), \
             patch.object(box_init, "set_ch1_ch2_scale_10v"):
            # The shared box initializer is reached after an intermediate JB
            # relay reset has invalidated the old APx handle.
            box_init.run_init_jbox_stby(screen)
        self.assertLess(events.index("APX CONFIGURED"), events.index("GENERATOR CONFIG"))

    def test_verified_ch1_shutdown_uses_only_ch1_and_shared_lock(self):
        handle = MagicMock()
        lock = threading.Lock()
        handle.query.side_effect = ["ON", "OFF"]
        owner = SimpleNamespace(psu_inst=handle, psu_lock=lock)

        with patch("psu.psu_helpers.time.sleep"):
            self.assertTrue(ensure_psu_channel_off(owner, 1))

        self.assertEqual(
            [item.args[0] for item in handle.write.call_args_list],
            ["OUTP CH1,OFF"],
        )
        self.assertEqual(handle.query.call_args_list, [call("OUTP? CH1"), call("OUTP? CH1")])

    def test_already_off_skips_write_but_requires_readback(self):
        handle = MagicMock()
        handle.query.return_value = "OFF"
        owner = SimpleNamespace(psu_inst=handle, psu_lock=threading.Lock())
        with patch("psu.psu_helpers.time.sleep"):
            self.assertTrue(ensure_psu_channel_off(owner, 1))
        handle.write.assert_not_called()
        handle.query.assert_called_once_with("OUTP? CH1")

    def test_invalid_readback_and_transport_failure_fail_closed(self):
        handle = MagicMock()
        handle.query.side_effect = ["UNKNOWN", "ON"]
        owner = SimpleNamespace(psu_inst=handle, psu_lock=threading.Lock())
        with patch("psu.psu_helpers.time.sleep"):
            self.assertFalse(ensure_psu_channel_off(None, 1))
        handle.write.assert_not_called()
        handle.query.assert_not_called()

        handle.query.side_effect = ["UNKNOWN", "ON"]
        lock = threading.Lock()
        owner = SimpleNamespace(psu_inst=handle, psu_lock=lock)
        with patch("psu.psu_helpers.time.sleep"):
            self.assertFalse(ensure_psu_channel_off(owner, 1))
        handle.write.assert_not_called()
        handle.query.assert_called_once_with("OUTP? CH1")

        handle.reset_mock()
        handle.query.side_effect = OSError("VISA failure")
        owner = SimpleNamespace(psu_inst=handle, psu_lock=lock)
        with patch("psu.psu_helpers.time.sleep"):
            self.assertFalse(ensure_psu_channel_off(owner, 1))
        handle.write.assert_not_called()
        handle.query.assert_called_once_with("OUTP? CH1")

    def test_transport_failure_recovers_only_psu_then_reads_actual_ch1_state(self):
        old_handle = MagicMock()
        old_handle.query.side_effect = OSError("VI_ERROR_IO: USBTMC removed")
        new_handle = MagicMock()
        new_handle.query.return_value = "OFF"
        manager = object()

        class Owner:
            def __init__(self):
                self.psu_inst = old_handle
                self.psu_lock = threading.RLock()
                self.resource_managers = {"psu": manager}
                self.psu_connection = "USB::RIGOL::DP832"
                self.psu_identity = "RIGOL TECHNOLOGIES,DP832,123,1.0"
                self.publications = []

            def publish_psu_session(self, handle, source, **kwargs):
                self.publications.append((handle, source, kwargs))
                self.psu_inst = handle
                if kwargs.get("resource_name"):
                    self.psu_connection = kwargs["resource_name"]
                if kwargs.get("identity"):
                    self.psu_identity = kwargs["identity"]

        owner = Owner()
        with patch("psu.psu_helpers.time.sleep"), \
             patch("psu.psu_helpers.open_fresh_dp832_session",
                   return_value=(new_handle, "USB::RIGOL::DP832", "RIGOL TECHNOLOGIES,DP832,123,1.0")) as recover:
            self.assertTrue(ensure_psu_channel_off(owner, 1))

        recover.assert_called_once_with(
            manager, owner.psu_lock, preferred_resource="USB::RIGOL::DP832",
            expected_identity="RIGOL TECHNOLOGIES,DP832,123,1.0",
            targeted_discovery=True,
        )
        self.assertIs(owner.psu_inst, new_handle)
        self.assertEqual(len(owner.publications), 2)
        self.assertIsNone(owner.publications[0][0])
        self.assertIs(owner.publications[1][0], new_handle)
        old_handle.write.assert_not_called()
        new_handle.write.assert_not_called()
        new_handle.query.assert_called_once_with("OUTP? CH1")

    def test_targeted_dp832_discovery_does_not_open_other_visa_resources(self):
        from psu.psu_helpers import open_fresh_dp832_session

        psu_handle = MagicMock()
        psu_handle.query.return_value = "RIGOL TECHNOLOGIES,DP832,123,1.0"
        manager = MagicMock()
        manager.list_resources.return_value = (
            "USB0::0x1AB1::0x0E11::PSU::INSTR",
        )
        manager.open_resource.return_value = psu_handle

        handle, resource, _identity = open_fresh_dp832_session(
            manager, threading.RLock(), targeted_discovery=True,
        )

        self.assertIs(handle, psu_handle)
        self.assertEqual(resource, "USB0::0x1AB1::0x0E11::PSU::INSTR")
        manager.list_resources.assert_called_once_with(
            "USB?*::0x1AB1::0x0E11::*::INSTR"
        )
        manager.open_resource.assert_called_once_with(resource, timeout=3000)

    def test_single_and_full_relay_reset_stop_when_psu_transport_is_unrecoverable(self):
        for module in (jb_seq_s, jb_seq):
            with self.subTest(module=module.__name__):
                failed_handle = MagicMock()
                failed_handle.query.side_effect = OSError("VI_ERROR_IO: USBTMC removed")
                owner = SimpleNamespace(
                    psu_inst=failed_handle, psu_lock=threading.RLock(),
                    resource_managers={}, psu_connection=None, psu_identity=None,
                )
                screen = SimpleNamespace(
                    psu_owner=owner, psu_inst=failed_handle, psu_lock=owner.psu_lock,
                    check_abort=MagicMock(), log_signal=SimpleNamespace(emit=MagicMock()),
                )
                with patch("psu.psu_helpers.time.sleep"), \
                     patch.object(module, "ensure_apx_generator_off_for_relay_reset") as apx_shutdown, \
                     patch.object(module.STM32RelayController, "send_with_retry") as relay:
                    with self.assertRaisesRegex(RuntimeError, "CH1 OFF"):
                        module._relay_reset(screen)
                failed_handle.write.assert_not_called()
                relay.assert_not_called()
                apx_shutdown.assert_not_called()

    def test_junction_box_reset_uses_authoritative_psu_owner_not_screen_cache(self):
        for module in (jb_seq, jb_seq_s):
            with self.subTest(module=module.__name__):
                lock = threading.RLock()
                authoritative, stale = MagicMock(), MagicMock()
                authoritative.query.return_value = "OFF"
                owner = SimpleNamespace(psu_inst=authoritative, psu_lock=lock)
                screen = SimpleNamespace(
                    psu_owner=owner, psu_inst=stale, psu_lock=lock,
                    check_abort=MagicMock(), log_signal=SimpleNamespace(emit=MagicMock()),
                )
                with patch.object(module, "ensure_apx_generator_off_for_relay_reset", return_value=True), \
                     patch.object(module.STM32RelayController, "send_with_retry", return_value=True), \
                     patch.object(module.time, "sleep"):
                    module._relay_reset(screen)
                stale.write.assert_not_called()
                stale.query.assert_not_called()
                authoritative.write.assert_not_called()
                authoritative.query.assert_called_once_with("OUTP? CH1")

    def test_ch1_shutdown_never_uses_selected_channel_context(self):
        """A channel-specific OFF cannot accidentally target selected CH3."""
        states = {1: "ON", 2: "ON", 3: "ON"}
        active_channel = {"value": 3}

        class ChannelAwarePSU:
            def __init__(self):
                self.commands = []

            def query(self, command):
                self.commands.append(("query", command))
                if command.startswith("OUTP? CH"):
                    return states[int(command[-1])]
                if command == "OUTP?":
                    return states[active_channel["value"]]
                raise AssertionError(f"Unexpected PSU query: {command}")

            def write(self, command):
                self.commands.append(("write", command))
                if command.startswith("INST:NSEL "):
                    active_channel["value"] = int(command[-1])
                elif command.startswith("OUTP CH"):
                    channel = int(command[7])
                    states[channel] = "OFF"
                elif command == "OUTP OFF":
                    states[active_channel["value"]] = "OFF"
                else:
                    raise AssertionError(f"Unexpected PSU write: {command}")

        handle = ChannelAwarePSU()
        owner = SimpleNamespace(psu_inst=handle, psu_lock=threading.Lock())
        with patch("psu.psu_helpers.time.sleep"):
            self.assertTrue(ensure_psu_channel_off(owner, 1))

        self.assertEqual(states, {1: "OFF", 2: "ON", 3: "ON"})
        self.assertEqual(handle.commands, [
            ("query", "OUTP? CH1"),
            ("write", "OUTP CH1,OFF"),
            ("query", "OUTP? CH1"),
        ])

    def _exercise_reset(self, module):
        events = []
        apx_open = {"value": True}
        screen = SimpleNamespace(
            psu_inst=MagicMock(), psu_lock=threading.Lock(),
            check_abort=MagicMock(side_effect=lambda: events.append("abort-check")),
            log_signal=SimpleNamespace(emit=MagicMock()),
        )
        def generator_off(_screen):
            print(f"[{module.time.strftime('%H:%M:%S')}] APx Generator OFF verified")
            events.append("APX GENERATOR OFF VERIFIED")
            return True
        terminal = StringIO()
        with patch.object(module, "ensure_psu_channel_off", return_value=True), \
                patch.object(module, "ensure_apx_generator_off_for_relay_reset",
                             side_effect=generator_off), \
                patch.object(STM32RelayController, "send_with_retry",
                             side_effect=lambda *_: events.append("RELAY RESET") or True) as reset, \
                patch.object(module.time, "sleep"), redirect_stdout(terminal):
            module._relay_reset(screen)
        self.assertEqual(events, ["abort-check", "APX GENERATOR OFF VERIFIED", "RELAY RESET"])
        reset.assert_called_once_with(STM32RelayController.set_default_states)
        self.assertTrue(apx_open["value"])
        messages = [entry.args[0] for entry in screen.log_signal.emit.call_args_list]
        self.assertNotIn("APx Generator OFF verified", messages)
        self.assertNotIn("Starting intermediate relay switching", messages)
        terminal_lines = terminal.getvalue().splitlines()
        self.assertEqual(sum("APx Generator OFF verified" in line for line in terminal_lines), 1)
        self.assertEqual(sum("Starting intermediate relay switching" in line for line in terminal_lines), 1)
        self.assertLess(
            next(i for i, line in enumerate(terminal_lines) if "APx Generator OFF verified" in line),
            next(i for i, line in enumerate(terminal_lines) if "Starting intermediate relay switching" in line),
        )

    def _exercise_shutdown_then_reset_order(self, module):
        events = []
        apx_open = {"value": True}
        screen = SimpleNamespace(
            psu_inst=MagicMock(), psu_lock=threading.Lock(), check_abort=MagicMock(),
            log_signal=SimpleNamespace(emit=MagicMock()),
        )

        def generator_off(_screen):
            print(f"[{module.time.strftime('%H:%M:%S')}] APx Generator OFF verified")
            events.append("GENERATOR OFF VERIFIED")
            return True

        def reset(*_args):
            self.assertTrue(apx_open["value"], "APx must stay open during relay reset")
            self.assertEqual(events[-1], "GENERATOR OFF VERIFIED")
            events.append("RELAY RESET")
            return True

        with patch.object(module, "ensure_psu_channel_off", return_value=True), \
                patch.object(module, "ensure_apx_generator_off_for_relay_reset", side_effect=generator_off), \
                patch.object(STM32RelayController, "send_with_retry", side_effect=reset), \
                patch.object(module.time, "sleep"):
            module._relay_reset(screen)
        self.assertEqual(events, ["GENERATOR OFF VERIFIED", "RELAY RESET"])
        self.assertTrue(apx_open["value"])

    def test_full_test_relay_reset_order(self):
        self._exercise_shutdown_then_reset_order(jb_seq)

    def test_single_test_relay_reset_order(self):
        self._exercise_shutdown_then_reset_order(jb_seq_s)

    def test_ch1_failure_skips_apx_shutdown_and_relay_reset(self):
        for module in (jb_seq, jb_seq_s):
            with self.subTest(module=module.__name__):
                screen = SimpleNamespace(
                    psu_inst=MagicMock(), psu_lock=threading.Lock(),
                    check_abort=MagicMock(),
                    log_signal=SimpleNamespace(emit=MagicMock()),
                )
                with patch.object(module, "ensure_psu_channel_off", return_value=False), \
                        patch.object(STM32RelayController, "send_with_retry") as relay, \
                        patch.object(module, "ensure_apx_generator_off_for_relay_reset") as apx_shutdown:
                    with self.assertRaisesRegex(RuntimeError, "CH1 OFF"):
                        module._relay_reset(screen)
                relay.assert_not_called()
                apx_shutdown.assert_not_called()
                screen.check_abort.assert_called_once_with()

    def test_apx_shutdown_failure_prevents_relay_reset(self):
        for module in (jb_seq, jb_seq_s):
            with self.subTest(module=module.__name__):
                screen = SimpleNamespace(
                    psu_inst=MagicMock(), psu_lock=threading.Lock(), check_abort=MagicMock(),
                    log_signal=SimpleNamespace(emit=MagicMock()),
                )
                with patch.object(module, "ensure_psu_channel_off", return_value=True), \
                     patch.object(module, "ensure_apx_generator_off_for_relay_reset",
                                  side_effect=RuntimeError("APx Exit failed")), \
                     patch.object(STM32RelayController, "send_with_retry") as relay, \
                     patch.object(module.time, "sleep"):
                    with self.assertRaisesRegex(RuntimeError, "APx generator shutdown failed"):
                        module._relay_reset(screen)
                relay.assert_not_called()
                self.assertTrue(any(
                    "APx generator shutdown failed" in entry.args[0] and entry.args[1]
                    for entry in screen.log_signal.emit.call_args_list
                ))

    def test_relay_failure_does_not_log_success(self):
        for module in (jb_seq, jb_seq_s):
            with self.subTest(module=module.__name__):
                screen = SimpleNamespace(
                    psu_inst=MagicMock(), psu_lock=threading.Lock(),
                    check_abort=MagicMock(),
                    log_signal=SimpleNamespace(emit=MagicMock()),
                )
                with patch.object(module, "ensure_psu_channel_off", return_value=True), \
                        patch.object(module, "ensure_apx_generator_off_for_relay_reset", return_value=True), \
                        patch.object(STM32RelayController, "send_with_retry", return_value=False), \
                        patch.object(module.time, "sleep"):
                    with self.assertRaisesRegex(RuntimeError, "Relay default-state reset failed"):
                        module._relay_reset(screen)
                messages = [c.args[0] for c in screen.log_signal.emit.call_args_list]
                self.assertIn("ERROR: Failed to set all relays to default states", messages)
                self.assertNotIn("All relays successfully set to default states", messages)


class JunctionConnectorBoundaryTests(unittest.TestCase):
    """Mock the Single Test Junction Box flow to verify connector boundaries."""

    def _run_flow(self, reset_callback=None, connectors=None, screen_out=None):
        events = []

        class LogSignal:
            def emit(self, message, error=False):
                events.append(("log", message, error))

        class OperatorEvent:
            def clear(self):
                events.append(("clear",))

            def wait(self):
                events.append(("ack",))

        screen = SimpleNamespace(
            log_signal=LogSignal(), operator_event=OperatorEvent(),
            show_popup_signal=SimpleNamespace(emit=lambda *args: events.append(("popup", args[1]))),
            check_abort=lambda: None,
            selected_tests=["USER PRIMARY INTERCOM CHANNEL TEST::ICS VOLUME TEST"],
            selected_connectors=list(connectors or jb_seq_s._CONNECTOR_ORDER),
        )
        if screen_out is not None:
            screen_out.append(screen)

        def reset(_screen):
            preceding = events[-1] if events else None
            events.append(("reset",))
            if reset_callback:
                reset_callback(events, preceding)

        common_patches = [
            patch.object(jb_seq_s, "_relay_reset", side_effect=reset),
            patch.object(jb_seq_s, "_connector_image", return_value=None),
            patch.object(jb_seq_s.box_init, "run_init_jbox"),
            patch.object(jb_seq_s.box_init, "run_init_jbox_stby"),
            patch.object(jb_seq_s.power_supply, "run_norm"),
            patch.object(jb_seq_s.power_supply, "run_stby"),
            patch.object(jb_seq_s, "_run_norm_for_connector"),
            patch.object(jb_seq_s, "_run_stby_for_connector"),
            patch.object(jb_seq_s, "_run_ground_crew_configs"),
            patch.object(jb_seq_s, "_has_ground_crew_tests", return_value=False),
            patch.object(jb_seq_s, "reset_row_offset"),
            patch.object(jb_seq_s, "reset_column_offset"),
            patch.object(jb_seq_s.time, "sleep"),
            patch.object(jb_seq_s.QApplication, "processEvents"),
            patch.object(STM32RelayController, "send_with_retry", return_value=True),
        ]
        with common_patches[0], common_patches[1], common_patches[2], common_patches[3], \
                common_patches[4], common_patches[5], common_patches[6], common_patches[7], \
                common_patches[8], common_patches[9], common_patches[10], common_patches[11], \
                common_patches[12], common_patches[13], common_patches[14]:
            jb_seq_s.run(screen)
        return events, screen

    @staticmethod
    def _popup_index(events, action, connector):
        fragment = f"{action} J63 Connector {'to' if action == 'Connect' else 'from'} {connector} Connector"
        return next(i for i, event in enumerate(events)
                    if event[0] == "popup" and fragment in event[1])

    def test_each_connector_transition_reuses_pre_disconnect_reset(self):
        events, _screen = self._run_flow()
        connectors = jb_seq_s._CONNECTOR_ORDER
        for previous, following in zip(connectors, connectors[1:]):
            with self.subTest(boundary=f"{previous}->{following}"):
                disconnect = self._popup_index(events, "Disconnect", previous)
                connect = self._popup_index(events, "Connect", following)
                self.assertEqual(events[disconnect + 1][0], "ack")
                self.assertEqual(events[connect + 1][0], "ack")
                self.assertFalse(any(event[0] == "reset"
                                     for event in events[disconnect + 1:connect]))
                preceding_stby = max(i for i, event in enumerate(events[:disconnect])
                                     if event[0] == "log" and
                                     "COMPLETED STANDBY MODE" in event[1] and previous in event[1])
                self.assertEqual(sum(event[0] == "reset"
                                     for event in events[preceding_stby + 1:disconnect]), 1)

    def test_norm_stby_reset_and_popup_order_remain_intact(self):
        events, _screen = self._run_flow()
        for connector in jb_seq_s._CONNECTOR_ORDER:
            completed_norm = next(i for i, event in enumerate(events)
                                  if event[0] == "log" and
                                  f"COMPLETED NORMAL MODE" in event[1] and connector in event[1])
            self.assertEqual(events[completed_norm + 1][0], "reset")
            disconnect = self._popup_index(events, "Disconnect", connector)
            completed_stby = next(i for i, event in enumerate(events[:disconnect])
                                  if event[0] == "log" and
                                  "COMPLETED STANDBY MODE" in event[1] and connector in event[1])
            self.assertEqual(sum(event[0] == "reset"
                                 for event in events[completed_stby + 1:disconnect]), 1)
        self.assertEqual(self._popup_index(events, "Connect", "J103") > 0, True)

    def test_failed_pre_disconnect_reset_stops_before_disconnect_popup(self):
        def fail_after_j103_stby(events, preceding):
            if preceding and preceding[0] == "log" and "COMPLETED STANDBY MODE" in preceding[1] \
                    and "J103" in preceding[1]:
                raise RuntimeError("Relay default-state reset failed - aborting test run")

        # The callback above is reached for all resets; fail only at J103's post-STBY reset.
        with self.assertRaisesRegex(RuntimeError, "Relay default-state reset failed"):
            self._run_flow(fail_after_j103_stby)

    def test_final_selected_connector_reset_precedes_disconnect_for_one_through_four(self):
        ordered = jb_seq_s._CONNECTOR_ORDER
        for count in range(1, 5):
            with self.subTest(connector_count=count):
                events, screen = self._run_flow(connectors=ordered[:count])
                final_connector = ordered[count - 1]
                stby = next(i for i, event in enumerate(events)
                            if event[0] == "log" and "COMPLETED STANDBY MODE" in event[1]
                            and final_connector in event[1])
                reset = next(i for i, event in enumerate(events[stby + 1:], stby + 1)
                             if event[0] == "reset")
                disconnect = self._popup_index(events, "Disconnect", final_connector)
                self.assertLess(stby, reset)
                self.assertLess(reset, disconnect)
                self.assertTrue(screen._jbox_final_relay_reset_verified)
                self.assertEqual(sum(event[0] == "reset" for event in events[stby + 1:disconnect]), 1)

    def test_failed_last_connector_reset_does_not_mark_final_reset_verified(self):
        screens = []
        def fail_last(events, preceding):
            if preceding and preceding[0] == "log" and "COMPLETED STANDBY MODE" in preceding[1]:
                raise RuntimeError("final reset failed")
        with self.assertRaisesRegex(RuntimeError, "final reset failed"):
            self._run_flow(fail_last, connectors=jb_seq_s._CONNECTOR_ORDER[:1], screen_out=screens)
        # The failed reset prevents the disconnect popup and never marks success.
        self.assertFalse(screens[0]._jbox_final_relay_reset_verified)



if __name__ == "__main__":
    unittest.main()
