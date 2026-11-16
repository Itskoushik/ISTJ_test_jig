"""Mocked coverage for the Single Test / Equipment Self Test CH3 lifecycle."""
import threading
import unittest
import builtins
import faulthandler
import io
import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PyQt5.QtWidgets import QApplication
from screens import single_test_interface as single
from screens import full_test_screen
from core import dmm_reader
from core.stm32_commands import STM32RelayController
from tests.unit_test.source_reading import read_python_source

_crash_stream = io.StringIO()
_real_open = builtins.open


def _safe_open(file, *args, **kwargs):
    if str(file).lower().endswith("hal_crash.log"):
        return _crash_stream
    return _real_open(file, *args, **kwargs)


with patch("builtins.open", _safe_open), patch.object(faulthandler, "enable"):
    import main3


class SingleTestCH3LifecycleTests(unittest.TestCase):
    def test_single_test_recovery_is_owned_locally_and_uses_shared_tracker(self):
        source = read_python_source(single.__file__)
        module = ast.parse(source)
        screen_class = next(
            node for node in module.body
            if isinstance(node, ast.ClassDef) and node.name == "SingleTestScreen"
        )
        reconnect = next(
            node for node in screen_class.body
            if isinstance(node, ast.FunctionDef) and node.name == "_background_reconnect_exclusive"
        )
        segment = ast.get_source_segment(source, reconnect)
        self.assertIn("self._enable_ch3_and_sync_istj()", segment)
        self.assertIn("self._restore_relays_after_confirmed_sync(readiness)", segment)
        self.assertNotIn("FullTestScreen", segment)
        self.assertIn("from core.relay_state_tracker import RelayStateTracker", source)
        self.assertIn("install_relay_hooks(self)", source)
        self.assertNotIn("_full_test_recovery_call", source)

    def test_full_test_reconnect_is_channel_addressed_and_defers_ch1(self):
        source = read_python_source(full_test_screen.__file__)
        module = ast.parse(source)
        screen_class = next(
            node for node in module.body
            if isinstance(node, ast.ClassDef) and node.name == "FullTestScreen"
        )
        reconnect = next(
            node for node in screen_class.body
            if isinstance(node, ast.FunctionDef) and node.name == "_background_reconnect_exclusive"
        )
        commands = [node.value for node in ast.walk(reconnect)
                    if isinstance(node, ast.Constant) and isinstance(node.value, str)]
        segment = ast.get_source_segment(source, reconnect)
        required = [
            ":OUTP CH1,OFF", "self._enable_ch3_and_sync_istj()",
            "self._restore_relays_after_confirmed_sync(readiness)",
            "self._relay_recovery_pending_current_command = True",
        ]
        positions = [segment.index(command) for command in required]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn(":OUTP CH3,OFF", commands)
        self.assertNotIn(":OUTP CH1,ON", commands)
        self.assertNotIn("OUTP OFF", commands)
        self.assertNotIn("OUTP ON", commands)
        self.assertNotIn("OUTP?", commands)
        self.assertNotIn("INST:NSEL 1", commands)
        self.assertNotIn("INST:NSEL 3", commands)

        sync = next(
            node for node in screen_class.body
            if isinstance(node, ast.FunctionDef) and node.name == "_enable_ch3_and_sync_istj"
        )
        sync_segment = ast.get_source_segment(source, sync)
        self.assertLess(sync_segment.index("if ch3_state == \"OFF\":"), sync_segment.index(":OUTP CH3,ON"))
        self.assertLess(
            sync_segment.index(":OUTP CH3,ON"),
            sync_segment.index('state = str(inst.query(":OUTP? CH3"))'),
        )
        self.assertIn("return self._sync_istj_once()", sync_segment)

        istj_sync = next(
            node for node in screen_class.body
            if isinstance(node, ast.FunctionDef) and node.name == "_sync_istj_once"
        )
        istj_sync_segment = ast.get_source_segment(source, istj_sync)
        self.assertIn("STM32RelayController.sync()", istj_sync_segment)
        self.assertIn("_last_sync_rx_empty", istj_sync_segment)
        self.assertNotIn("get_device_info", istj_sync_segment)
        self.assertNotIn("wait_until_ready", istj_sync_segment)

        finish = next(
            node for node in screen_class.body
            if isinstance(node, ast.FunctionDef) and node.name == "_finish_recovered_relay_operation"
        )
        finish_segment = ast.get_source_segment(source, finish)
        self.assertLess(finish_segment.index(":OUTP CH1,ON"), finish_segment.index(":OUTP? CH1"))

    def _startup_screen(self, ch3_responses):
        psu = MagicMock()
        commands = []
        psu.write.side_effect = commands.append

        def query(command):
            commands.append(command.lstrip(":"))
            if command == "*IDN?":
                return "RIGOL,DP832,PSU0001,1.0"
            if command.lstrip(":") == "OUTP? CH3":
                return ch3_responses.pop(0)
            return ""

        psu.query.side_effect = query
        scope_inst = MagicMock()
        scope_inst.query.return_value = "TEKTRONIX,MSO,1234,1.0"
        log_signal = SimpleNamespace(emit=MagicMock())
        screen = SimpleNamespace(
            abort_event=threading.Event(), device_listeners=[],
            voltage_monitor_thread=None, voltage_stop_event=threading.Event(),
            voltage_value=0.0, current_value=0.0,
            voltage_label_refresh_signal=SimpleNamespace(emit=MagicMock()),
            psu_inst=psu, psu_lock=threading.RLock(), psu_owner=None,
            rm=object(), find_psu=MagicMock(),
            osc_conn=SimpleNamespace(
                instrument=scope_inst, close_instrument_only=MagicMock(),
                _is_oscilloscope=MagicMock(return_value=True),
            ),
            log_signal=log_signal, commands=commands,
            _emit_startup_hardware_status=MagicMock(),
        )
        screen._psu_transaction = single.SingleTestScreen._psu_transaction.__get__(screen)
        return screen

    def test_startup_ch3_on_is_verified_before_istj_sync(self):
        screen = self._startup_screen(["OFF", "ON"])
        with patch.object(dmm_reader, "ensure_dmm_connected", return_value=True), \
             patch.object(STM32RelayController, "prepare_and_sync",
                          return_value="SYNC_CONFIRMED") as sync, \
             patch.object(QApplication, "instance", return_value=None):
            ready, error = single.SingleTestScreen._prepare_startup_hardware(screen)
        self.assertTrue(ready, error)
        on_index = screen.commands.index("OUTP CH3,ON")
        verified_index = screen.commands.index("OUTP? CH3", on_index + 1)
        self.assertLess(on_index, verified_index)
        sync.assert_called_once()

    def test_startup_leaves_already_on_ch3_untouched_and_accepts_empty_sync_state(self):
        screen = self._startup_screen(["ON"])
        with patch.object(dmm_reader, "ensure_dmm_connected", return_value=True), \
             patch.object(STM32RelayController, "prepare_and_sync",
                          return_value="ALREADY_SYNCED") as sync, \
             patch.object(QApplication, "instance", return_value=None):
            ready, error = single.SingleTestScreen._prepare_startup_hardware(screen)
        self.assertTrue(ready, error)
        self.assertNotIn("OUTP CH3,ON", screen.commands)
        sync.assert_called_once()

    def test_unknown_ch3_or_failed_sync_blocks_startup(self):
        unknown = self._startup_screen(["ERROR"])
        with patch.object(dmm_reader, "ensure_dmm_connected", return_value=True), \
             patch.object(STM32RelayController, "prepare_and_sync") as sync, \
             patch.object(QApplication, "instance", return_value=None):
            ready, error = single.SingleTestScreen._prepare_startup_hardware(unknown)
        self.assertFalse(ready)
        self.assertIn("CH3", error)
        sync.assert_not_called()

        failed = self._startup_screen(["ON"])
        with patch.object(dmm_reader, "ensure_dmm_connected", return_value=True), \
             patch.object(STM32RelayController, "prepare_and_sync",
                          return_value="CONTROLLER_UNAVAILABLE"), \
             patch.object(QApplication, "instance", return_value=None):
            ready, error = single.SingleTestScreen._prepare_startup_hardware(failed)
        self.assertFalse(ready)
        self.assertEqual(error, "Microcontroller connection failed. Test was not started.")
        self.assertTrue(any("ISTJ Controller" in str(call) for call in failed._emit_startup_hardware_status.call_args_list))

    def test_equipment_self_check_opens_directly_without_ch3_entry_gate(self):
        events = []
        class Signal:
            def disconnect(self):
                pass
            def connect(self, *_args):
                pass
        class RefreshThread:
            def __init__(self, monitor, worker, returning_from_test=False):
                events.append(("refresh_created", returning_from_test))
                self.finished_ok = Signal()
                self.failed = Signal()
                self.searching = Signal()
                self.finished = Signal()
            def start(self):
                events.append(("refresh_started",))

        previous = MagicMock()
        previous.hide.side_effect = lambda: events.append(("previous_hidden",))
        previous.isVisible.return_value = True
        psu = MagicMock()
        worker = SimpleNamespace(device_status={"PSU (Power Supply)": True}, psu_inst=psu)
        monitor = SimpleNamespace(
            _listeners=[], _reconnect_timer=SimpleNamespace(start=MagicMock(), stop=MagicMock()),
            device_disconnected=Signal(), device_reconnected=Signal(),
            start_all=lambda _worker: events.append(("monitor_started",)),
        )
        screen = MagicMock()
        screen.showMaximized.side_effect = lambda: events.append(("screen_shown",))
        screen.return_to_test_selection = Signal()
        screen.set_scanning_lock=MagicMock()
        screen.on_device_disconnected=MagicMock()
        screen.on_device_reconnected=MagicMock()

        def construct_screen(**_kwargs):
            events.append(("screen_constructed", previous.isVisible()))
            return screen

        app = main3.HALApplication.__new__(main3.HALApplication)
        app._connection_screen = SimpleNamespace(worker=worker)
        app._active_monitor = None
        app._visited_test_mode = False
        app.current_screen = previous
        app.device_status = {}
        with patch.object(main3, "EquipmentSelfCheckScreen", side_effect=construct_screen), \
             patch.object(main3, "_SelfTestRefreshThread", RefreshThread), \
             patch("devices.device_monitor.DeviceMonitor", return_value=monitor):
            main3.HALApplication.show_equipment_self_check(app)

        self.assertEqual(events[0], ("screen_constructed", True))
        self.assertEqual(events[1], ("previous_hidden",))
        self.assertLess(events.index(("screen_shown",)), events.index(("monitor_started",)))
        self.assertNotIn(("refresh_created", False), events)
        self.assertFalse(any(event[0] == "refresh_started" for event in events))
        self.assertIs(app.current_screen, screen)
        psu.query.assert_not_called()
        psu.write.assert_not_called()

    def test_equipment_entry_after_test_resumes_registry_monitor_without_refresh(self):
        events = []
        class Signal:
            def disconnect(self):
                pass
            def connect(self, *_args):
                pass
        class RefreshThread:
            def __init__(self, monitor, worker, returning_from_test=False):
                events.append(returning_from_test)
                self.finished_ok = Signal()
                self.failed = Signal()
                self.searching = Signal()
                self.finished = Signal()
            def start(self):
                pass
        previous = MagicMock()
        worker = SimpleNamespace(device_status={})
        monitor = SimpleNamespace(
            _listeners=[], _reconnect_timer=SimpleNamespace(start=MagicMock(), stop=MagicMock()),
            device_disconnected=Signal(), device_reconnected=Signal(),
            resume_equipment_monitoring=MagicMock(),
        )
        screen = MagicMock()
        screen.return_to_test_selection = Signal()
        screen.set_scanning_lock=MagicMock()
        app = main3.HALApplication.__new__(main3.HALApplication)
        app._connection_screen = SimpleNamespace(worker=worker)
        app._active_monitor = monitor
        app._visited_test_mode = True
        app.current_screen = previous
        app.device_status = {}
        with patch.object(main3, "EquipmentSelfCheckScreen", return_value=screen), \
             patch.object(main3, "_SelfTestRefreshThread", RefreshThread):
            main3.HALApplication.show_equipment_self_check(app)
        self.assertEqual(events, [])
        monitor.resume_equipment_monitoring.assert_called_once_with(worker)
        self.assertFalse(app._visited_test_mode)

    def test_completion_keeps_ch3_on_after_successful_relay_reset(self):
        order = []
        screen = SimpleNamespace(
            init_thread=None, psu_thread=None,
            stop_voltage_monitoring=MagicMock(), device_listeners=[],
            _reconnect_lock=threading.Lock(),
            _abort_shutdown_psu_ch1_ch2=MagicMock(side_effect=lambda *_a, **_k: order.append("ch1_ch2_off") or True),
            unfreeze_psu_front_panel=MagicMock(),
            psu_send_command=MagicMock(),
            log_signal=SimpleNamespace(emit=MagicMock()),
        )
        thread = single.CompletionCleanupThread(screen)
        with patch.object(single, "_turn_off_apx_generator_for_cleanup",
                          side_effect=lambda *_a: order.append("apx_off") or True), \
             patch.object(single, "_reset_relays_with_diagnostics",
                          side_effect=lambda *_a: order.append("relay_reset") or True), \
             patch.object(single, "_set_ch3_output_verified",
                          side_effect=lambda *_a, **_k: order.append("ch3_off") or True), \
             patch.object(single.QApplication, "instance", return_value=None):
            thread.run()
        self.assertEqual(thread.result, (True, ""))
        self.assertEqual(order, ["ch1_ch2_off", "apx_off", "relay_reset"])

    def test_completion_skips_only_preverified_junction_box_final_reset(self):
        screen = SimpleNamespace(
            init_thread=None, psu_thread=None,
            stop_voltage_monitoring=MagicMock(), device_listeners=[],
            _reconnect_lock=threading.Lock(), abort_event=threading.Event(),
            _jbox_final_relay_reset_verified=True,
            _abort_shutdown_psu_ch1_ch2=MagicMock(return_value=True),
            unfreeze_psu_front_panel=MagicMock(), psu_send_command=MagicMock(),
            log_signal=SimpleNamespace(emit=MagicMock()),
        )
        thread = single.CompletionCleanupThread(screen)
        with patch.object(single, "_turn_off_apx_generator_for_cleanup", return_value=True), \
             patch.object(single, "_reset_relays_with_diagnostics") as reset, \
             patch.object(single.QApplication, "instance", return_value=None):
            thread.run()
        self.assertEqual(thread.result, (True, ""))
        reset.assert_not_called()

    def test_abort_state_does_not_use_junction_box_flag_to_skip_completion_reset(self):
        abort_event = threading.Event()
        abort_event.set()
        screen = SimpleNamespace(
            init_thread=None, psu_thread=None,
            stop_voltage_monitoring=MagicMock(), device_listeners=[],
            _reconnect_lock=threading.Lock(), abort_event=abort_event,
            _jbox_final_relay_reset_verified=True,
            _abort_shutdown_psu_ch1_ch2=MagicMock(return_value=True),
            unfreeze_psu_front_panel=MagicMock(), psu_send_command=MagicMock(),
            log_signal=SimpleNamespace(emit=MagicMock()),
        )
        thread = single.CompletionCleanupThread(screen)
        with patch.object(single, "_turn_off_apx_generator_for_cleanup", return_value=True), \
             patch.object(single, "_reset_relays_with_diagnostics", return_value=True) as reset, \
             patch.object(single.QApplication, "instance", return_value=None):
            thread.run()
        self.assertEqual(thread.result, (True, ""))
        reset.assert_called_once_with(screen, "normal test completion")

    def test_completion_does_not_turn_ch3_off_when_relay_reset_fails(self):
        screen = SimpleNamespace(
            init_thread=None, psu_thread=None,
            stop_voltage_monitoring=MagicMock(), device_listeners=[],
            _reconnect_lock=threading.Lock(),
            _abort_shutdown_psu_ch1_ch2=MagicMock(return_value=True),
            unfreeze_psu_front_panel=MagicMock(),
            psu_send_command=MagicMock(),
            log_signal=SimpleNamespace(emit=MagicMock()),
        )
        thread = single.CompletionCleanupThread(screen)
        with patch.object(single, "_turn_off_apx_generator_for_cleanup", return_value=True), \
             patch.object(single, "_reset_relays_with_diagnostics", return_value=False), \
             patch.object(single, "_set_ch3_output_verified") as ch3_off, \
             patch.object(single.QApplication, "instance", return_value=None):
            thread.run()
        self.assertFalse(thread.result[0])
        ch3_off.assert_not_called()

    def test_ch3_shutdown_uses_explicit_target_and_verifies_raw_off(self):
        lock = threading.RLock()
        psu = MagicMock()
        psu.resource_name = "USB::DP832"
        psu.query.side_effect = ["ON", "OFF"]
        owner = SimpleNamespace(psu_inst=psu, psu_lock=lock)
        screen = SimpleNamespace(psu_owner=owner, psu_lock=lock, psu_inst=psu)
        with patch.object(single.QApplication, "instance", return_value=None):
            self.assertTrue(single._set_ch3_output_verified(screen, "OFF", "unit test"))
        psu.write.assert_called_once_with("OUTP CH3,OFF")
        self.assertEqual(psu.query.call_args_list, [
            unittest.mock.call("OUTP? CH3"), unittest.mock.call("OUTP? CH3"),
        ])

    def test_ch3_off_readback_still_on_is_failure_with_error_queue_diagnostic(self):
        lock = threading.RLock()
        psu = MagicMock()
        psu.resource_name = "USB::DP832"
        psu.query.side_effect = ["ON", "ON", "-200,Execution error", "RIGOL,DP832,SN1,1"]
        owner = SimpleNamespace(psu_inst=psu, psu_lock=lock)
        screen = SimpleNamespace(psu_owner=owner, psu_lock=lock, psu_inst=psu)
        with patch.object(single.QApplication, "instance", return_value=None), \
             patch.object(single, "_worker_diagnostic") as diagnostic:
            self.assertFalse(single._set_ch3_output_verified(screen, "OFF", "unit test"))
        psu.write.assert_called_once_with("OUTP CH3,OFF")
        self.assertTrue(any("readback mismatch" in str(call) for call in diagnostic.call_args_list))


class FullTestStartupCH3Tests(unittest.TestCase):
    def _screen(self, state, after_write="ON"):
        lock = threading.RLock()
        psu = MagicMock()
        psu.query.side_effect = [state, after_write]
        owner = SimpleNamespace(psu_inst=psu, psu_lock=lock)
        screen = SimpleNamespace(psu_owner=owner, psu_lock=lock, psu_inst=psu)
        screen._psu_transaction = full_test_screen.FullTestScreen._psu_transaction.__get__(screen)
        return screen, psu

    def test_full_test_startup_leaves_ch3_on_without_redundant_command(self):
        screen, psu = self._screen("ON")
        self.assertTrue(full_test_screen.FullTestScreen._ensure_startup_ch3(screen))
        psu.write.assert_not_called()
        psu.query.assert_called_once_with("OUTP? CH3")

    def test_full_test_startup_explicitly_enables_and_verifies_ch3_when_off(self):
        screen, psu = self._screen("OFF", "1")
        self.assertTrue(full_test_screen.FullTestScreen._ensure_startup_ch3(screen))
        self.assertEqual(psu.write.call_args_list, [
            unittest.mock.call("SOUR3:VOLT 5.0"),
            unittest.mock.call("SOUR3:CURR 1.0"),
            unittest.mock.call("OUTP CH3,ON"),
        ])
        self.assertEqual(psu.query.call_args_list, [
            unittest.mock.call("OUTP? CH3"), unittest.mock.call("OUTP? CH3"),
        ])

    def test_full_test_startup_unknown_or_unverified_ch3_fails(self):
        unknown, _ = self._screen("BAD")
        with self.assertRaisesRegex(RuntimeError, "unknown"):
            full_test_screen.FullTestScreen._ensure_startup_ch3(unknown)
        failed, _ = self._screen("OFF", "ON?\n")
        with self.assertRaisesRegex(RuntimeError, "not verified"):
            full_test_screen.FullTestScreen._ensure_startup_ch3(failed)


if __name__ == "__main__":
    unittest.main()
