"""Regression tests for benign ISTJ sync replies and startup status logs."""

import threading
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import MethodType, SimpleNamespace
from unittest.mock import MagicMock, call, patch

from core.stm32_commands import STM32RelayController
from screens import full_test_screen, single_test_interface
from core import dmm_reader
from devices import apx_analyzer
from tests import box_init


class IstjReadinessTests(unittest.TestCase):
    def test_empty_reply_is_not_ready_and_does_not_use_device_info_fallback(self):
        with patch.object(STM32RelayController, "_cached_port", "COM6"), \
             patch.object(STM32RelayController, "sync",
                          side_effect=lambda: setattr(STM32RelayController, "_last_sync_rx_empty", True) or False) as sync, \
             patch.object(STM32RelayController, "get_device_info", return_value={"ack": True}) as health_probe:
            result = STM32RelayController.wait_until_ready(max_attempts=1, delay=0)

        self.assertEqual(result, "CONTROLLER_UNAVAILABLE")
        sync.assert_called_once_with()
        health_probe.assert_not_called()

    def test_valid_sync_reply_is_success(self):
        with patch.object(STM32RelayController, "sync", return_value=True):
            self.assertEqual(
                STM32RelayController.wait_until_ready(max_attempts=1, delay=0),
                "SYNC_CONFIRMED",
            )

    def test_invalid_nonempty_response_remains_unready(self):
        with patch.object(STM32RelayController, "_cached_port", "COM6"), \
             patch.object(STM32RelayController, "_last_sync_rx_empty", False), \
             patch.object(STM32RelayController, "sync", return_value=False), \
             patch.object(STM32RelayController, "get_device_info", return_value=None):
            self.assertEqual(
                STM32RelayController.wait_until_ready(max_attempts=1, delay=0),
                "CONTROLLER_UNAVAILABLE",
            )

    def test_serial_failure_and_missing_port_remain_unready(self):
        for cached_port in ("COM6", None):
            with self.subTest(cached_port=cached_port), \
                 patch.object(STM32RelayController, "_cached_port", cached_port), \
                 patch.object(STM32RelayController, "_last_sync_rx_empty", False), \
                 patch.object(STM32RelayController, "sync", return_value=False), \
                 patch.object(STM32RelayController, "get_device_info", return_value=None), \
                 patch("core.stm32_commands.time.sleep"):
                self.assertEqual(
                    STM32RelayController.wait_until_ready(max_attempts=2, delay=0),
                    "CONTROLLER_UNAVAILABLE",
                )


class StartupStatusTests(unittest.TestCase):
    SCREEN_TYPES = (
        single_test_interface.SingleTestScreen,
        full_test_screen.FullTestScreen,
    )
    EXPECTED = [
        "PSU Connected",
        "DMM Connected",
        "Oscilloscope Connected",
        "Microcontroller Connected ✓",
    ]

    def _screen(self, screen_type):
        psu = MagicMock()
        psu.query.side_effect = lambda command: (
            "RIGOL,DP832,PSU0001,1.0" if command == "*IDN?" else "1"
        )
        scope_inst = MagicMock()
        scope_inst.query.return_value = "TEKTRONIX,MSO,1234,1.0"
        signal = SimpleNamespace(emit=MagicMock())
        screen = SimpleNamespace(
            abort_event=threading.Event(), device_listeners=[], voltage_monitor_thread=None,
            voltage_stop_event=threading.Event(), voltage_value=0.0, current_value=0.0,
            voltage_label_refresh_signal=SimpleNamespace(emit=MagicMock()),
            psu_inst=psu, psu_lock=threading.RLock(), rm=object(), find_psu=MagicMock(),
            osc_conn=SimpleNamespace(
                instrument=scope_inst, close_instrument_only=MagicMock(),
                _is_oscilloscope=MagicMock(return_value=True),
            ),
            log_signal=signal,
        )
        screen._emit_startup_hardware_status = MethodType(
            screen_type._emit_startup_hardware_status, screen,
        )
        screen._psu_transaction = screen_type._psu_transaction.__get__(screen)
        if screen_type is full_test_screen.FullTestScreen:
            screen._ensure_startup_ch3 = full_test_screen.FullTestScreen._ensure_startup_ch3.__get__(screen)
        return screen

    def _prepare_startup(self, screen_type, screen):
        # Isolate this screen-level test from any application DeviceMonitor
        # left active by other tests in the same discovery process.
        with patch.object(single_test_interface.QApplication, "instance", return_value=None), \
             patch("devices.apx_analyzer.validate_registered_apx_session",
                   return_value=(True, "")):
            return screen_type._prepare_startup_hardware(screen)

    def test_both_screens_emit_clean_statuses_in_startup_order_and_keep_timing_in_terminal(self):
        for screen_type in self.SCREEN_TYPES:
            with self.subTest(screen=screen_type.__name__):
                screen = self._screen(screen_type)
                output = StringIO()
                with patch.object(dmm_reader, "validate_dmm_for_startup", return_value=True), \
                     patch.object(STM32RelayController, "prepare_and_sync", return_value="SYNC_CONFIRMED"), \
                     redirect_stdout(output):
                    ready, error = self._prepare_startup(screen_type, screen)

                self.assertTrue(ready, error)
                messages = [call.args[0] for call in screen.log_signal.emit.call_args_list]
                self.assertEqual(messages, self.EXPECTED)
                self.assertEqual(messages.count("Microcontroller Connected ✓"), 1)
                terminal = output.getvalue()
                self.assertIn("[STARTUP TIMING] PSU discovery", terminal)
                self.assertIn("start=", terminal)
                self.assertIn("end=", terminal)
                self.assertIn("elapsed_ms=", terminal)


    def test_status_helper_suppresses_unchanged_state_and_reports_transitions(self):
        for screen_type in self.SCREEN_TYPES:
            with self.subTest(screen=screen_type.__name__):
                signal = SimpleNamespace(emit=MagicMock())
                screen = SimpleNamespace(log_signal=signal)
                screen_type._emit_startup_hardware_status(screen, "PSU", True)
                screen_type._emit_startup_hardware_status(screen, "PSU", True)
                screen_type._emit_startup_hardware_status(screen, "PSU", False)
                self.assertEqual(signal.emit.call_args_list, [
                    unittest.mock.call("PSU Connected", False),
                    unittest.mock.call("PSU Connection Failed", True),
                ])

    def test_istj_status_is_clean_and_emitted_once_per_start_attempt(self):
        for screen_type in self.SCREEN_TYPES:
            with self.subTest(screen=screen_type.__name__):
                signal = SimpleNamespace(emit=MagicMock())
                screen = SimpleNamespace(log_signal=signal, _startup_hardware_status={})
                screen_type._emit_startup_hardware_status(screen, "ISTJ Controller", True)
                screen_type._emit_startup_hardware_status(screen, "ISTJ Controller", True)
                self.assertEqual(signal.emit.call_args_list, [
                    unittest.mock.call("Microcontroller Connected ✓", False),
                ])
                screen._startup_hardware_status.pop("ISTJ Controller", None)
                screen_type._emit_startup_hardware_status(screen, "ISTJ Controller", False)
                self.assertEqual(signal.emit.call_args_list[-1], unittest.mock.call(
                    "Microcontroller connection failed. Test was not started.", True
                ))

    def test_failed_dmm_is_reported_without_a_connected_message(self):
        for screen_type in self.SCREEN_TYPES:
            with self.subTest(screen=screen_type.__name__):
                screen = self._screen(screen_type)
                with patch.object(dmm_reader, "validate_dmm_for_startup", return_value=False), \
                     patch.object(STM32RelayController, "prepare_and_sync",
                                  return_value="SYNC_CONFIRMED") as readiness:
                    ready, _ = self._prepare_startup(screen_type, screen)
                self.assertFalse(ready)
                messages = [call.args[0] for call in screen.log_signal.emit.call_args_list]
                self.assertIn("PSU Connected", messages)
                self.assertIn("DMM Connection Failed", messages)
                self.assertNotIn("DMM Connected", messages)
                self.assertIn("Microcontroller Connected ✓", messages)
                readiness.assert_called_once()

    def test_startup_dmm_recovery_diagnostics_go_to_terminal(self):
        for screen_type in self.SCREEN_TYPES:
            with self.subTest(screen=screen_type.__name__):
                signal = SimpleNamespace(emit=MagicMock())
                screen = SimpleNamespace(
                    _hardware_startup_diagnostics=True, log_signal=signal,
                )
                output = StringIO()
                with redirect_stdout(output):
                    dmm_reader._log_recovery_message(
                        screen, "[DMM] Targeted reconnect failed: timeout", True,
                    )
                signal.emit.assert_not_called()
                self.assertIn("[DMM] Targeted reconnect failed: timeout", output.getvalue())

    def test_apx_startup_success_and_failure_use_clean_status_only(self):
        for screen_type in self.SCREEN_TYPES:
            with self.subTest(screen=screen_type.__name__, result="success"):
                signal = SimpleNamespace(emit=MagicMock())
                screen = SimpleNamespace(
                    log_signal=signal, _startup_hardware_status={},
                    _emit_startup_hardware_status=MethodType(
                        screen_type._emit_startup_hardware_status,
                        SimpleNamespace(log_signal=signal, _startup_hardware_status={}),
                    ),
                )
                # Bind status reporting to the same screen object used by the
                # APx setup helper.
                screen._emit_startup_hardware_status = MethodType(
                    screen_type._emit_startup_hardware_status, screen,
                )
                fake_apx = MagicMock()
                fake_apx.Version.SoftwareVersion = "9.2"
                fake_apx.IsDemoMode = False
                output = StringIO()
                with patch.object(apx_analyzer, "apx", fake_apx), \
                     patch.object(apx_analyzer, "kill_apx"), \
                     patch.object(apx_analyzer, "connect_apx", return_value=(True, fake_apx)), \
                     patch.object(apx_analyzer.time, "sleep"), redirect_stdout(output):
                    self.assertTrue(apx_analyzer.configure_apx(screen))
                self.assertEqual(signal.emit.call_args_list, [])
                self.assertEqual(
                    sum("APx Connected" in line for line in output.getvalue().splitlines()), 1,
                )
                self.assertIn("[APX STARTUP] APx configuration applied successfully.", output.getvalue())

            with self.subTest(screen=screen_type.__name__, result="failure"):
                signal = SimpleNamespace(emit=MagicMock())
                screen = SimpleNamespace(log_signal=signal, _startup_hardware_status={})
                screen._emit_startup_hardware_status = MethodType(
                    screen_type._emit_startup_hardware_status, screen,
                )
                output = StringIO()
                with patch.object(apx_analyzer, "apx", None), \
                     patch.object(apx_analyzer, "kill_apx"), \
                     patch.object(apx_analyzer, "connect_apx", return_value=(False, None)), \
                     patch.object(apx_analyzer, "_show_retry_popup"), \
                     patch.object(apx_analyzer.time, "sleep"), redirect_stdout(output):
                    self.assertFalse(apx_analyzer.configure_apx(screen))
                self.assertEqual(signal.emit.call_args_list, [
                    unittest.mock.call("APx Initialization Failed", True),
                ])
                self.assertIn("APx Initialization Failed", output.getvalue())
                self.assertIn("[APX STARTUP] APx could not connect", output.getvalue())

    def test_apx_initializing_status_is_terminal_only(self):
        signal = SimpleNamespace(emit=MagicMock())
        screen = SimpleNamespace(log_signal=signal)
        output = StringIO()
        with redirect_stdout(output):
            box_init._log_apx_status(screen, "APx Initializing")
        self.assertRegex(output.getvalue().strip(), r"^\[\d{2}:\d{2}:\d{2}\] APx Initializing$")
        signal.emit.assert_not_called()

    def test_initialization_timing_is_not_sent_to_running_logs(self):
        for module, screen_type in (
            (single_test_interface, single_test_interface.SingleTestScreen),
            (full_test_screen, full_test_screen.FullTestScreen),
        ):
            with self.subTest(screen=screen_type.__name__):
                signal = SimpleNamespace(emit=MagicMock())
                screen = SimpleNamespace(log_signal=signal)
                thread = SimpleNamespace(start=MagicMock())
                with patch.object(module, "InitializationThread", return_value=thread), \
                     redirect_stdout(StringIO()) as terminal:
                    screen_type._launch_initialization_timed(screen)
                self.assertIn("[STARTUP TIMING] Initialization worker launch", terminal.getvalue())
                self.assertIn("start=", terminal.getvalue())
                self.assertIn("end=", terminal.getvalue())
                self.assertIn("elapsed_ms=", terminal.getvalue())
                signal.emit.assert_not_called()


class WorkerDiagnosticRoutingTests(unittest.TestCase):
    SCREEN_MODULES = (single_test_interface, full_test_screen)

    def test_worker_diagnostics_are_terminal_only_and_statuses_remain_operator_visible(self):
        for module in self.SCREEN_MODULES:
            with self.subTest(screen=module.__name__):
                screen_type = module.SingleTestScreen if module is single_test_interface else module.FullTestScreen
                signal = SimpleNamespace(emit=MagicMock())
                screen = SimpleNamespace(log_signal=signal)
                output = StringIO()
                with redirect_stdout(output):
                    module._worker_diagnostic(screen, "PSU recovery retry details")
                    screen_type._emit_startup_hardware_status(screen, "PSU", True)
                self.assertIn("PSU recovery retry details", output.getvalue())
                self.assertEqual(signal.emit.call_args_list, [call("PSU Connected", False)])

    def test_startup_worker_exception_traceback_is_terminal_only(self):
        for module in self.SCREEN_MODULES:
            with self.subTest(screen=module.__name__):
                prepared = []
                screen = SimpleNamespace(
                    _prepare_startup_hardware=MagicMock(side_effect=RuntimeError("mock discovery failure"))
                )
                worker = module.StartupPreparationThread(screen)
                worker.prepared.connect(lambda ok, message: prepared.append((ok, message)))
                output = StringIO()
                with redirect_stdout(output):
                    worker.run()
                self.assertFalse(prepared[0][0])
                self.assertIn("mock discovery failure", output.getvalue())
                self.assertIn("Traceback", output.getvalue())

    def test_dmm_apx_and_recovery_details_are_terminal_with_concise_ui_failures(self):
        signal = SimpleNamespace(emit=MagicMock())
        screen = SimpleNamespace(log_signal=signal)
        output = StringIO()
        with redirect_stdout(output):
            dmm_reader._report_dmm_read_error(screen, "voltage", ValueError("bad reply"))
            apx_analyzer._report_apx_worker_error(screen, "measurement", RuntimeError("COM failure"))
            full_test_screen._worker_diagnostic(screen, "reconnect attempt 2 failed: transport timeout")

        terminal = output.getvalue()
        self.assertIn("bad reply", terminal)
        self.assertIn("COM failure", terminal)
        self.assertIn("reconnect attempt 2 failed", terminal)
        self.assertEqual(signal.emit.call_args_list, [
            call("DMM reading failed (voltage); see terminal diagnostics.", True),
            call("APx measurement failed; see terminal diagnostics.", True),
        ])


if __name__ == "__main__":
    unittest.main()
