"""Mock-only tests for the Single/Full Test confirmed-abort hardware sequence."""

import threading
from contextlib import ExitStack
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from screens import full_test_screen, single_test_interface
from core import excel_logger
import main3
_RealPSUShutdownThread = main3.PSUShutdownThread


class _LogSignal:
    def __init__(self):
        self.messages = []

    def emit(self, message, is_error=False):
        self.messages.append((message, is_error))


class _MemoryCursor:
    End = 1

    def __init__(self, widget):
        self.widget = widget

    def movePosition(self, _position):
        pass

    def insertText(self, value, *_args):
        self.widget.contents += value


class _MemoryLogWidget:
    def __init__(self):
        self.contents = ""
        self.events = []

    def textCursor(self):
        return _MemoryCursor(self)

    def currentCharFormat(self):
        return SimpleNamespace(setForeground=lambda _color: None)

    def setTextCursor(self, _cursor):
        pass

    def ensureCursorVisible(self):
        pass

    def clear(self):
        self.events.append("clear")
        self.contents = ""


class _ScreenLogSignal:
    def __init__(self, screen_type, screen):
        self.screen_type = screen_type
        self.screen = screen

    def emit(self, message, error=False):
        self.screen_type.append_log(self.screen, message, error)


class UserAbortSequenceTests(unittest.TestCase):
    def setUp(self):
        self._shutdown_rm = MagicMock()
        self._shutdown_rm.list_resources.return_value = ()
        self._shutdown_rm_patcher = patch.object(
            main3.pyvisa, "ResourceManager", return_value=self._shutdown_rm
        )
        self._shutdown_rm_patcher.start()

    def tearDown(self):
        self._shutdown_rm_patcher.stop()

    def _screen(self, screen_type, module, query_states=None):
        events = []
        handle = MagicMock()
        states = iter(query_states or ["OFF", "OFF"])
        handle.query.side_effect = lambda command: (
            events.append(f"QUERY {command}") or next(states)
        )
        handle.write.side_effect = lambda command: events.append(command)
        owner = SimpleNamespace(psu_inst=handle, psu_lock=threading.RLock())
        screen = SimpleNamespace(
            psu_owner=owner,
            psu_inst=handle,
            psu_lock=owner.psu_lock,
            log_signal=_LogSignal(),
            abort_event=threading.Event(),
            operator_event=threading.Event(),
            _psu_ready_event=threading.Event(),
            _reconnect_generation=0,
            _psu_shutdown_in_progress=False,
            _skip_relay_reset_on_abort=False,
            _user_abort_cleanup_active=False,
            _abort_relay_reset_result="not_attempted",
            _abort_save_choice="discard",
            psu_thread=None,
            init_thread=None,
            channel_ocp_limits={},
            _ocp_tripped_channels=set(),
            device_listeners=[],
            test_running=True,
            _disconnect_done=False,
            _psu_error_handled=False,
            _disconnect_in_progress=False,
            _reconnect_in_progress=False,
            _awaiting_reconnect_ack=False,
            _reconnect_event=threading.Event(),
            ui_reset_after_abort_signal=SimpleNamespace(emit=MagicMock()),
        )
        screen._psu_transaction = screen_type._psu_transaction.__get__(screen)
        screen._abort_shutdown_psu_ch1_ch2 = lambda stage, command_off=True, **kwargs: screen_type._abort_shutdown_psu_ch1_ch2(
            screen, stage, command_off=command_off, **kwargs,
        )
        screen.unfreeze_psu_front_panel = MagicMock()
        screen.psu_send_command = lambda command: events.append(f"PSU {command}")
        screen.stop_voltage_monitoring = MagicMock()
        screen._events = events
        screen._handle = handle
        return screen

    def _run_internal(self, screen_type, module, screen, reset_relays=True,
                      generator_result=True, generator_error=None, relay_result=True,
                      relay_callback=None):
        # Confirmed-abort cleanup begins with the cancellation event set. The
        # final relay sweep must temporarily bypass that worker-stop signal.
        screen.abort_event.set()

        def generator(*_args, **_kwargs):
            screen._events.append("APX OFF")
            if generator_error:
                raise generator_error
            return generator_result

        def relay(*_args, **_kwargs):
            screen._events.append("RELAY RESET")
            if relay_callback is not None:
                return relay_callback()
            return relay_result

        patches = [
            patch.object(module, "get_apx", return_value=object()),
            patch.object(module, "generator_control", side_effect=generator),
            patch.object(module, "read_generator_state", return_value=False),
            patch.object(module.STM32RelayController, "send_with_retry", side_effect=relay),
            patch.object(module, "finalize_report"),
            patch.object(module, "remove_tuning_hooks"),
            patch.object(module.RelayStateTracker, "clear"),
            patch.object(module.time, "sleep"),
        ]
        remove_apx_hooks = patch.object(module, "remove_apx_recovery_hooks")
        remove_relay_hooks = patch.object(module, "remove_relay_hooks")
        patches.extend([remove_apx_hooks, remove_relay_hooks])
        with ExitStack() as stack:
            for active_patch in patches:
                active_mock = stack.enter_context(active_patch)
                if active_patch is remove_apx_hooks:
                    apx_hook_mock = active_mock
                elif active_patch is remove_relay_hooks:
                    relay_hook_mock = active_mock
            close_session = stack.enter_context(patch.object(module, "close_apx"))
            screen_type.abort_test_internal(
                screen, reset_relays, user_abort_sequence=True,
            )
        close_session.assert_not_called()
        if module is full_test_screen:
            apx_hook_mock.assert_called_once_with()
            relay_hook_mock.assert_called_once_with()
        else:
            apx_hook_mock.assert_not_called()
            # Single Test installs the shared acknowledged-relay tracker at
            # start, so its abort cleanup must release that global hook too.
            relay_hook_mock.assert_called_once_with()

    def _completion_screen(self):
        return SimpleNamespace(
            _psu_error_handled=False, _disconnect_in_progress=False,
            stop_voltage_monitoring=MagicMock(), unfreeze_psu_front_panel=MagicMock(),
            psu_send_command=MagicMock(), device_listeners=[],
            _turn_off_psu_channels=MagicMock(), test_running=True,
            start_btn=MagicMock(), back_btn=MagicMock(), lock_btn=MagicMock(), abort_btn=MagicMock(),
            is_junction_box_mode=lambda: False,
            log_signal=_LogSignal(), log_text=SimpleNamespace(clear=MagicMock()),
            logs_history=[], _per_test_results={}, overall_test_passed=True,
            channel_ocp_limits={}, _ocp_tripped_channels=set(),
            _disconnect_done=False, _reconnect_in_progress=False,
            voltage_stop_event=threading.Event(), abort_event=threading.Event(),
            operator_event=threading.Event(), _reconnect_event=threading.Event(),
            _awaiting_reconnect_ack=False, _psu_ready_event=threading.Event(),
            osc_conn=None,
            alhx_combo=SimpleNamespace(currentText=lambda: "N200 - ALH2"),
            jbox_combo=SimpleNamespace(currentText=lambda: "No Junction Box"),
            alhx_serial=SimpleNamespace(text=lambda: "STBX123"),
            jbox_serial=SimpleNamespace(text=lambda: ""),
            unlock_configuration=MagicMock(),
        )

    def _assert_abort_then_application_shutdown(self, screen_type, module, purpose):
        screen = self._screen(screen_type, module)
        owner = SimpleNamespace(
            psu_inst=screen._handle,
            psu_lock=screen.psu_lock,
            psu_connection="USB::RIGOL::DP832",
            resource_managers={"psu": MagicMock()},
            device_status={"PSU (Power Supply)": True},
        )
        screen.psu_owner = owner
        screen._handle.query.side_effect = lambda command: (
            screen._events.append(f"QUERY {command}")
            or ("OFF" if command in ("OUTP?", "OUTP? CH3")
                else "RIGOL TECHNOLOGIES,DP832,TEST,1.0")
        )

        self._run_internal(
            screen_type,
            module,
            screen,
            reset_relays=True,
        )

        # Confirmed abort owns only CH1/CH2; the borrowed authoritative
        # ConnectionWorker session and shared lock must survive for Disconnect
        # or application exit to perform the all-channel sweep.
        self.assertIs(owner.psu_inst, screen._handle)
        self.assertIs(screen.psu_owner, owner)
        self.assertIs(screen.psu_lock, owner.psu_lock)
        screen._handle.close.assert_not_called()

        screen._handle.query.reset_mock()
        screen._handle.write.reset_mock()
        screen._handle.query.side_effect = lambda command: (
            screen._events.append(f"QUERY {command}") or
            ("RIGOL TECHNOLOGIES,DP832,TEST,1.0" if command == "*IDN?" else "OFF")
        )
        if purpose == "disconnect":
            app = main3.HALApplication.__new__(main3.HALApplication)
            app._psu_owner = owner
            app._connection_screen = None
            app._active_monitor = None
            app._self_test_refresh_thread = None
            app.current_screen = None
            app._psu_shutdown_done = False
            app._shutdown_in_progress = False
            app._shutdown_thread = None
            app._shutdown_target = None
            app._shutdown_diagnostic = ""
            app._shutdown_action = "exit"
            app._shutdown_callback = None
            selection = SimpleNamespace(device_listeners=[])
            disconnect_results = []

            class _Signal:
                def connect(self, callback):
                    self.callback = callback
                def emit(self):
                    self.callback()

            class _SynchronousShutdown:
                def __init__(self, *args, **kwargs):
                    self.args = args
                    self.kwargs = kwargs
                    self.finished = _Signal()
                    self.success = False
                    self.diagnostic = ""
                    self.already_disconnected = False
                def start(self):
                    worker = _RealPSUShutdownThread(*self.args, **self.kwargs)
                    worker.run()
                    self.success = worker.success
                    self.diagnostic = worker.diagnostic
                    self.already_disconnected = worker.already_disconnected
                    self.verified_off = worker.verified_off
                    self.finished.emit()

            with patch.object(main3, "PSUShutdownThread", _SynchronousShutdown), \
                 patch("psu.psu_helpers.open_fresh_dp832_session",
                       side_effect=AssertionError("shutdown must reuse the authoritative session")) as discover, \
                 patch.object(main3.time, "sleep"), \
                 patch("devices.apx_analyzer.get_apx", return_value=None), \
                 patch("devices.apx_analyzer.close_apx") as close_apx:
                self.assertTrue(app._request_psu_disconnect(
                    selection,
                    lambda success, diagnostic, already:
                        disconnect_results.append((success, diagnostic, already)),
                ))
            worker = app._shutdown_thread
            self.assertEqual(len(disconnect_results), 1)
            self.assertTrue(disconnect_results[0][0], disconnect_results[0][1])
            self.assertFalse(disconnect_results[0][2])
            close_apx.assert_not_called()
            discover.assert_not_called()
        else:
            worker = _RealPSUShutdownThread(
                owner.psu_inst, owner.psu_lock, owner=owner, purpose=purpose,
            )
            with patch("psu.psu_helpers.open_fresh_dp832_session",
                       side_effect=AssertionError("shutdown must reuse the authoritative session")) as discover, \
                 patch.object(main3.time, "sleep"), \
                 patch("devices.apx_analyzer.get_apx", return_value=None), \
                 patch("devices.apx_analyzer.close_apx") as close_apx:
                worker.run()
            close_apx.assert_not_called()
            discover.assert_not_called()

        self.assertTrue(worker.success, worker.diagnostic)
        if purpose == "disconnect":
            self.assertTrue(worker.verified_off)
            self.assertEqual(screen._handle.write.call_args_list, [
                unittest.mock.call("OUTP CH3,OFF"),
            ])
            expected_queries = [unittest.mock.call("*IDN?"), unittest.mock.call("OUTP? CH3")]
        else:
            # Application exit sends channel-specific OFF writes without
            # output readbacks and leaves native VISA release to process teardown.
            self.assertFalse(worker.verified_off)
            self.assertEqual(screen._handle.write.call_args_list, [
                unittest.mock.call(":OUTP CH1,OFF"), unittest.mock.call(":OUTP CH2,OFF"),
                unittest.mock.call(":OUTP CH3,OFF"),
            ])
            expected_queries = []
        self.assertEqual(screen._handle.query.call_args_list, expected_queries)
        if purpose == "disconnect":
            screen._handle.close.assert_called_once_with()
            self.assertIsNone(owner.psu_inst)
        else:
            screen._handle.close.assert_not_called()
            self.assertIs(owner.psu_inst, screen._handle)

    def test_full_test_abort_then_test_selection_disconnect_shuts_ch3_only(self):
        self._assert_abort_then_application_shutdown(
            full_test_screen.FullTestScreen, full_test_screen, "disconnect"
        )

    def test_full_test_abort_then_application_exit_shuts_all_channels(self):
        self._assert_abort_then_application_shutdown(
            full_test_screen.FullTestScreen, full_test_screen, "exit"
        )

    def test_single_test_abort_then_test_selection_disconnect_shuts_ch3_only(self):
        self._assert_abort_then_application_shutdown(
            single_test_interface.SingleTestScreen, single_test_interface, "disconnect"
        )

    def test_single_test_abort_then_application_exit_shuts_all_channels(self):
        self._assert_abort_then_application_shutdown(
            single_test_interface.SingleTestScreen, single_test_interface, "exit"
        )

    def test_both_screens_send_ch1_ch2_off_then_verify_generator_then_reset(self):
        cases = (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        )
        for screen_type, module in cases:
            with self.subTest(screen=screen_type.__name__):
                screen = self._screen(screen_type, module)
                self._run_internal(screen_type, module, screen)
                events = screen._events
                ch1_off = events.index(":OUTP CH1,OFF")
                ch2_off = events.index(":OUTP CH2,OFF")
                apx = events.index("APX OFF")
                reset = events.index("RELAY RESET")
                self.assertLess(ch1_off, ch2_off)
                self.assertLess(ch2_off, apx)
                self.assertFalse(any(event.startswith("QUERY OUTP?") for event in events))
                self.assertLess(apx, reset)
                self.assertNotIn("APX CLOSE", events)
                self.assertEqual(events.count("RELAY RESET"), 1)
                self.assertNotIn("INST:NSEL 3", events)
                self.assertNotIn("OUTP CH3,OFF", events)
                self.assertEqual(screen._abort_relay_reset_result, "success")
                self.assertTrue(screen.abort_event.is_set())

    def test_immediate_shutdown_helper_touches_only_ch1_and_ch2(self):
        for screen_type, module in (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        ):
            with self.subTest(screen=screen_type.__name__):
                screen = self._screen(screen_type, module)
                self.assertTrue(
                    screen_type._abort_shutdown_psu_ch1_ch2(screen, "immediate abort")
                )
                self.assertEqual(
                    [item.args[0] for item in screen._handle.write.call_args_list],
                    [":OUTP CH1,OFF", "SOUR1:CURR:PROT:STAT OFF",
                     ":OUTP CH2,OFF", "SOUR2:CURR:PROT:STAT OFF"],
                )
                self.assertEqual(screen._handle.query.call_args_list, [
                    unittest.mock.call(":OUTP? CH1"), unittest.mock.call(":OUTP? CH2"),
                ])
                self.assertNotIn("INST:NSEL 3", screen._events)

    def test_failed_psu_off_write_skips_relay_reset_without_readback(self):
        for screen_type, module in (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        ):
            for case, failed_channel in (
                ("CH1 failed", 1),
                ("CH2 failed", 2),
            ):
                with self.subTest(screen=screen_type.__name__, case=case):
                    screen = self._screen(screen_type, module)
                    def write(command):
                        screen._events.append(command)
                        if command == f":OUTP CH{failed_channel},OFF":
                            raise OSError(f"CH{failed_channel} OFF write failed")
                    screen._handle.write.side_effect = write
                    self._run_internal(screen_type, module, screen)
                    self.assertNotIn("RELAY RESET", screen._events)
                    self.assertEqual(screen._abort_relay_reset_result, "skipped_unsafe_psu")
                    screen._handle.query.assert_not_called()
                    self.assertEqual(screen._events.count(":OUTP CH1,OFF"), 1)
                    self.assertEqual(screen._events.count(":OUTP CH2,OFF"), 1)

    def test_failed_generator_off_skips_relay_reset_and_restores_abort_event(self):
        for screen_type, module in (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        ):
            with self.subTest(screen=screen_type.__name__):
                screen = self._screen(screen_type, module)
                self._run_internal(
                    screen_type, module, screen,
                    generator_error=RuntimeError("generator OFF failed"),
                )
                events = screen._events
                self.assertNotIn("RELAY RESET", events)
                self.assertNotIn("APX CLOSE", events)
                self.assertEqual(screen._abort_relay_reset_result, "skipped_apx_generator_failed")
                self.assertFalse(screen._abort_apx_shutdown_ok)
                self.assertTrue(screen.abort_event.is_set())

    def test_generator_failure_skips_reset_and_unreliable_relay_bus_skips_reset(self):
        for screen_type, module in (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        ):
            with self.subTest(screen=screen_type.__name__, case="APx"):
                screen = self._screen(screen_type, module)
                self._run_internal(
                    screen_type, module, screen, generator_error=RuntimeError("APx failed"),
                )
                self.assertEqual(screen._events.count("RELAY RESET"), 0)
                self.assertEqual(screen._abort_relay_reset_result, "skipped_apx_generator_failed")

            with self.subTest(screen=screen_type.__name__, case="relay bus"):
                screen = self._screen(screen_type, module)
                screen._skip_relay_reset_on_abort = True
                self._run_internal(screen_type, module, screen, reset_relays=False)
                self.assertNotIn("RELAY RESET", screen._events)
                self.assertEqual(screen._abort_relay_reset_result, "skipped_unreliable_bus")

    def test_relay_failure_is_never_reported_as_success(self):
        screen_type, module = single_test_interface.SingleTestScreen, single_test_interface
        screen = self._screen(screen_type, module)
        self._run_internal(screen_type, module, screen, relay_result=False)
        self.assertEqual(screen._abort_relay_reset_result, "failed")
        messages = [message for message, _error in screen.log_signal.messages]
        self.assertTrue(any("Relay reset failed" in message for message in messages))
        self.assertFalse(any("Relay reset successful" in message for message in messages))

    def test_relay_reset_exception_is_reported_and_abort_state_is_restored(self):
        for screen_type, module in (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        ):
            with self.subTest(screen=screen_type.__name__):
                screen = self._screen(screen_type, module)
                terminal = StringIO()
                with redirect_stdout(terminal):
                    self._run_internal(
                        screen_type, module, screen,
                        relay_callback=lambda: (_ for _ in ()).throw(RuntimeError("relay bus failed")),
                    )
                self.assertEqual(screen._abort_relay_reset_result, "failed")
                self.assertTrue(screen.abort_event.is_set())
                messages = [message for message, _error in screen.log_signal.messages]
                self.assertIn("RuntimeError: relay bus failed", terminal.getvalue())

    def test_relay_failure_escalation_cannot_start_nested_all_channel_shutdown(self):
        for screen_type, module in (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        ):
            with self.subTest(screen=screen_type.__name__):
                screen = self._screen(screen_type, module)

                def escalate():
                    screen_type.abort_test_internal(screen, reset_relays=False)
                    return False

                self._run_internal(
                    screen_type, module, screen, relay_callback=escalate,
                )
                self.assertNotIn("INST:NSEL 3", screen._events)
                self.assertEqual(screen._abort_relay_reset_result, "failed")

    def test_abort_completion_reports_stored_result_in_both_screens(self):
        for screen_type in (
            single_test_interface.SingleTestScreen,
            full_test_screen.FullTestScreen,
        ):
            with self.subTest(screen=screen_type.__name__):
                signal = _LogSignal()
                screen = SimpleNamespace(
                    _popup_queue_lock=threading.Lock(), _popup_queue=[],
                    _popup_busy=True, log_text=SimpleNamespace(clear=MagicMock()),
                    logs_history=[], log_signal=signal,
                    start_btn=SimpleNamespace(setEnabled=MagicMock()),
                    back_btn=SimpleNamespace(setEnabled=MagicMock()),
                    abort_btn=SimpleNamespace(setEnabled=MagicMock(), setText=MagicMock()),
                    _abort_psu_off_results={1: True, 2: False},
                    _abort_apx_shutdown_ok=True,
                    _abort_relay_reset_result="failed",
                )
                terminal = StringIO()
                with redirect_stdout(terminal):
                    screen_type._on_abort_finished(screen)
                output = [message for message, _error in signal.messages]
                self.assertIn("PSU CH2 OFF command failed.", output)
                self.assertIn("PSU CH1 OFF command sent (final abort state)", terminal.getvalue())
                self.assertIn("PSU CH2 OFF command failed (final abort state)", terminal.getvalue())
                self.assertIn("Relay reset failed", output)
                self.assertNotIn("Relay reset successful", output)
                self.assertFalse(getattr(screen, "_abort_ui_logs_cleared", False))
                screen.start_btn.setEnabled.assert_called_with(False)
                self.assertFalse(hasattr(screen, "cleanup_retry_btn"))
                self.assertEqual(screen.log_text.clear.call_count, 0)
                self.assertEqual(screen.logs_history, [])


    def test_saved_abort_report_is_finalized_once_with_aborted_status(self):
        for screen_type, module, junction_box in (
            (single_test_interface.SingleTestScreen, single_test_interface, False),
            (full_test_screen.FullTestScreen, full_test_screen, True),
        ):
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(
                    alhx_combo=SimpleNamespace(currentText=lambda: "N200 - ALH2"),
                    jbox_combo=SimpleNamespace(currentText=lambda: "N200 - ALH4"),
                    alhx_serial=SimpleNamespace(text=lambda: "STBX123"),
                    jbox_serial=SimpleNamespace(text=lambda: "JNBX456"),
                    log_signal=_LogSignal(),
                )
                screen.is_junction_box_mode = lambda: junction_box
                model_short = screen.alhx_combo.currentText().replace("N200 - ", "N200-").replace(" ", "-")
                serial = (screen.jbox_serial.text() if junction_box
                          else screen.alhx_serial.text())
                with tempfile.TemporaryDirectory() as temp_dir:
                    report_path = Path(temp_dir) / "final.xlsx"
                    report_path.write_bytes(b"finalized workbook")
                    pdf_path = Path(temp_dir) / "pdfs" / "final.pdf"

                    def rename_with_requested_name(name):
                        renamed = Path(temp_dir) / f"{name}.xlsx"
                        renamed.write_bytes(b"finalized workbook")
                        return str(renamed)

                    with patch.object(module, "write_excel", return_value=True) as write, \
                        patch.object(module, "finalize_report", return_value=True) as finalize, \
                        patch.object(module, "rename_report", side_effect=rename_with_requested_name) as rename, \
                        patch.object(module, "export_test_report_pdf", return_value=pdf_path) as export, \
                        patch.object(module.QMessageBox, "information") as success:
                        screen_type._save_aborted_report(screen, model_short, junction_box, serial)

                    write.assert_called_once()
                    self.assertEqual(write.call_args.args, ("L6" if junction_box else "J6", "ABORTED"))
                    finalize.assert_called_once_with()
                    self.assertIn("_FAIL_ABORTED_", rename.call_args.args[0])
                    export.assert_called_once()
                    self.assertEqual(
                        Path(export.call_args.args[0]).name,
                        rename.call_args.args[0] + ".xlsx",
                    )
                    self.assertEqual(Path(export.call_args.args[0]).parent, Path(temp_dir).resolve())
                    success.assert_not_called()
                    self.assertEqual(screen._abort_report_result, "ABORTED")
                    with self.assertRaisesRegex(RuntimeError, "already been attempted"):
                        screen_type._save_aborted_report(screen, model_short, junction_box, serial)
                    export.assert_called_once()

    def test_abort_pdf_export_creates_verified_report_for_both_screens(self):
        from openpyxl import Workbook, load_workbook
        from dialogs import test_completion_dialog

        for screen_type, module, junction_box in (
            (single_test_interface.SingleTestScreen, single_test_interface, False),
            (full_test_screen.FullTestScreen, full_test_screen, True),
        ):
            with self.subTest(screen=screen_type.__name__), tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                excel_dir = root / "db" / "test report excel"
                pdf_dir = root / "test_reports" / "pdfs"
                excel_dir.mkdir(parents=True)
                source = excel_dir / "test_report_partial.xlsx"
                workbook = Workbook()
                workbook.active["A1"] = "Collected measurement before abort"
                workbook.save(source)
                workbook.close()
                active_file = excel_dir / "active_report_path.txt"

                screen = SimpleNamespace(
                    alhx_combo=SimpleNamespace(currentText=lambda: "N200 - ALH2"),
                    jbox_combo=SimpleNamespace(currentText=lambda: "N200 - ALH4"),
                    alhx_serial=SimpleNamespace(text=lambda: "STBX123"),
                    jbox_serial=SimpleNamespace(text=lambda: "JNBX456"),
                    log_signal=_LogSignal(),
                )
                screen.is_junction_box_mode = lambda: junction_box
                model_short = screen.alhx_combo.currentText().replace("N200 - ", "N200-").replace(" ", "-")
                serial = (screen.jbox_serial.text() if junction_box
                          else screen.alhx_serial.text())

                def mock_convert(_converter, xlsx_path, pdf_path):
                    self.assertTrue(Path(xlsx_path).is_file())
                    Path(pdf_path).write_bytes(b"%PDF-1.4 mocked non-empty report")

                with patch.object(excel_logger, "TEST_REPORT_OUTPUT_DIR", excel_dir), \
                        patch.object(excel_logger, "ACTIVE_FILE", active_file), \
                        patch.object(excel_logger, "CURRENT_REPORT_PATH", str(source)), \
                        patch.object(module, "TEST_REPORT_OUTPUT_DIR", excel_dir), \
                        patch.object(test_completion_dialog, "PDF_TEST_REPORTS_DIR", pdf_dir), \
                        patch.object(test_completion_dialog.TestCompletionModal,
                                     "_convert_xlsx_to_pdf", mock_convert), \
                        patch.object(module.QMessageBox, "information") as success:
                    screen_type._save_aborted_report(screen, model_short, junction_box, serial)

                self.assertTrue(Path(screen._abort_report_path).is_file())
                self.assertTrue(Path(screen._abort_pdf_path).is_file())
                self.assertGreater(Path(screen._abort_pdf_path).stat().st_size, 0)
                self.assertEqual(Path(screen._abort_pdf_path).parent, pdf_dir.resolve())
                self.assertTrue(Path(screen._abort_pdf_path).name.startswith("ABORT_"))
                self.assertIn("_FAIL_ABORTED_", Path(screen._abort_pdf_path).name)
                saved = load_workbook(screen._abort_report_path, data_only=True)
                self.assertEqual("Collected measurement before abort", saved.active["A1"].value)
                self.assertEqual("ABORTED", saved.active["L6" if junction_box else "J6"].value)
                saved.close()
                self.assertEqual([Path(screen._abort_pdf_path)], list(pdf_dir.glob("*.pdf")))
                success.assert_not_called()

    def test_abort_log_clear_is_last_and_late_messages_only_reach_logger(self):
        for screen_type, module in (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        ):
            with self.subTest(screen=screen_type.__name__):
                widget = _MemoryLogWidget()
                logger = MagicMock()
                screen = SimpleNamespace(
                    _popup_queue_lock=threading.Lock(), _popup_queue=[],
                    _popup_busy=True, log_text=widget,
                    logs_history=[("before", "recorded measurement", False)],
                    logger=logger, log_signal=None, _psu_error_handled=False,
                    _abort_ui_logs_cleared=False,
                    _abort_psu_off_results={1: True, 2: True},
                    _abort_apx_shutdown_ok=True,
                    _abort_relay_reset_result="success",
                    _abort_ch3_off_ok=True,
                    _parse_log_line=lambda message: [(message, "#cccccc")],
                )
                screen.log_signal = _ScreenLogSignal(screen_type, screen)

                # Simulate report-save failure before the worker's completion
                # signal; it must remain in Logger even if reconnect filtering
                # hides it from the screen.
                screen._psu_error_handled = True
                screen_type.append_log(screen, "Report save failed", True)
                self.assertIn("Report save failed", [call.args[0] for call in logger.log.call_args_list])
                screen._psu_error_handled = False

                # The abort_done callback runs only after abort cleanup returns.
                terminal = StringIO()
                with redirect_stdout(terminal):
                    screen_type._on_abort_finished(screen)
                self.assertEqual(widget.contents, "")
                self.assertEqual(widget.events, ["clear"])
                self.assertTrue(screen._abort_ui_logs_cleared)
                self.assertEqual(screen.logs_history, [])
                persisted = [call.args[0] for call in logger.log.call_args_list]
                self.assertIn("PSU CH2 OFF command sent", terminal.getvalue())
                self.assertIn("APx generator OFF confirmed", terminal.getvalue())
                self.assertIn("Relay reset successful", terminal.getvalue())

                history_length = len(screen.logs_history)
                widget_event_count = len(widget.events)
                screen_type.append_log(screen, "late queued worker diagnostic", True)
                self.assertEqual(len(screen.logs_history), history_length)
                self.assertEqual(len(widget.events), widget_event_count)
                self.assertEqual(logger.log.call_args.args[0], "late queued worker diagnostic")

    def test_abort_clear_does_not_delete_persistent_report_or_test_log(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            report = Path(temp_dir) / "ABORT_report.xlsx"
            test_log = Path(temp_dir) / "test_run.log"
            report.write_bytes(b"saved report")
            test_log.write_text("persistent diagnostic", encoding="utf-8")
            screen = SimpleNamespace(
                _popup_queue_lock=threading.Lock(), _popup_queue=[], _popup_busy=False,
                log_text=SimpleNamespace(clear=MagicMock()), logs_history=[("t", "entry", False)],
                log_signal=_LogSignal(), _abort_psu_off_results={1: True, 2: True},
                _abort_apx_shutdown_ok=True, _abort_relay_reset_result="success",
                _abort_ch3_off_ok=True,
            )
            single_test_interface.SingleTestScreen._on_abort_finished(screen)
            self.assertEqual(report.read_bytes(), b"saved report")
            self.assertEqual(test_log.read_text(encoding="utf-8"), "persistent diagnostic")

    def test_abort_report_save_or_discard_follows_hardware_cleanup(self):
        class Signal:
            def __init__(self):
                self.callback = None

            def connect(self, callback):
                self.callback = callback

        class ReportThread:
            def __init__(self, *_args):
                self.report_done = Signal()

            def start(self):
                events.append("report-start")

        for screen_type, module in (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        ):
            for choice in ("save", "discard"):
                with self.subTest(screen=screen_type.__name__, choice=choice):
                    events = ["CH1 verified", "CH2 verified", "relay reset", "abort worker finished"]
                    screen = SimpleNamespace(
                        _abort_report_request=("N200-ALH2", False, "SN") if choice == "save" else None,
                        _abort_report_finished=False,
                        _abort_report_started_after_cleanup=False,
                        _abort_discard_pending=(choice == "discard"),
                        _popup_queue_lock=threading.Lock(), _popup_queue=[], _popup_busy=True,
                        _abort_psu_off_results={1: True, 2: True},
                        _abort_apx_shutdown_ok=True, _abort_relay_reset_result="success",
                        _abort_ch3_off_ok=True,
                        back_btn=MagicMock(), start_btn=MagicMock(), abort_btn=MagicMock(),
                        log_signal=SimpleNamespace(emit=lambda message, _error=False: events.append(message)),
                        log_text=SimpleNamespace(clear=lambda: events.append("clear")),
                        logs_history=[], _abort_request_in_progress=True,
                        _on_abort_report_done=MagicMock(),
                    )
                    with patch.object(module, "AbortReportThread", ReportThread), \
                            patch.object(module, "discard_active_report", return_value=True) as discard:
                        screen_type._on_abort_finished(screen)
                    if choice == "save":
                        self.assertLess(events.index("relay reset"), events.index("report-start"))
                    else:
                        discard.assert_called_once_with()
                        self.assertLess(events.index("relay reset"), events.index("Partial report discarded."))
                        self.assertEqual(events[-1], "clear")
                    if choice == "discard":
                        screen.back_btn.setEnabled.assert_any_call(True)

    def test_normal_completion_still_finalizes_once_and_shows_completion_modal(self):
        for screen_type, module in (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        ):
            with self.subTest(screen=screen_type.__name__):
                screen = self._completion_screen()
                # A sticky intermediate error cannot override saved PASS.
                screen.overall_test_passed = False
                with patch.object(module, "get_report_test_result", return_value="PASS"), \
                        patch.object(module, "write_excel") as write, \
                        patch.object(module, "finalize_report") as finalize, \
                        patch.object(module, "rename_report", side_effect=lambda name: f"{name}.xlsx"), \
                        patch.object(module, "TestCompletionModal") as modal, \
                        patch.object(module, "generator_control"):
                    if module is full_test_screen:
                        with patch.object(module, "remove_apx_recovery_hooks"), \
                                patch.object(module, "remove_relay_hooks"):
                            screen_type._finish_test_completion(screen)
                    else:
                        screen_type._finish_test_completion(screen)
                self.assertEqual(write.call_args.args, ("J6", "PASS"))
                finalize.assert_called_once_with()
                modal.assert_called_once()
                modal.return_value.exec_.assert_called_once_with()
                screen.back_btn.setEnabled.assert_any_call(True)
                screen.log_text.clear.assert_called_once_with()

    def test_completion_result_matches_status_cell_filename_and_modal_for_both_screens(self):
        for screen_type, module in (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        ):
            for has_fail, expected in ((False, "PASS"), (True, "FAIL")):
                with self.subTest(screen=screen_type.__name__, result=expected):
                    screen = self._completion_screen()
                    screen.overall_test_passed = not has_fail
                    with patch.object(module, "get_report_test_result", return_value=("FAIL" if has_fail else "PASS")), \
                            patch.object(module, "write_excel") as write, \
                            patch.object(module, "finalize_report", return_value=True) as finalize, \
                            patch.object(module, "rename_report", side_effect=lambda name: f"{name}.xlsx") as rename, \
                            patch.object(module, "TestCompletionModal") as modal, \
                            patch.object(module, "generator_control"):
                        if module is full_test_screen:
                            with patch.object(module, "remove_apx_recovery_hooks"), \
                                    patch.object(module, "remove_relay_hooks"):
                                screen_type._finish_test_completion(screen)
                        else:
                            screen_type._finish_test_completion(screen)

                    self.assertEqual(write.call_args.args, ("J6", expected))
                    finalize.assert_called_once_with()
                    self.assertIn(f"_{expected}_", rename.call_args.args[0])
                    self.assertEqual(modal.call_args.kwargs["result"], expected)
                    self.assertTrue(modal.call_args.kwargs["save_as_pdf"])
                    self.assertEqual(
                        modal.call_args.kwargs["report_path"],
                        f"{rename.call_args.args[0]}.xlsx",
                    )
                    modal.return_value.exec_.assert_called_once_with()
                    self.assertTrue(screen.overall_test_passed)

    def test_completion_does_not_publish_when_report_finalization_fails(self):
        for screen_type, module in (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        ):
            for failed_stage in ("write", "finalize", "rename"):
                with self.subTest(screen=screen_type.__name__, stage=failed_stage):
                    screen = self._completion_screen()
                    write_result = False if failed_stage == "write" else True
                    finalize_result = False if failed_stage == "finalize" else True
                    rename_result = "test_report_unfinalized.xlsx" if failed_stage == "rename" else "ignored.xlsx"
                    with patch.object(module, "get_report_test_result", return_value="PASS"), \
                            patch.object(module, "write_excel", return_value=write_result) as write, \
                            patch.object(module, "finalize_report", return_value=finalize_result) as finalize, \
                            patch.object(module, "rename_report", return_value=rename_result) as rename, \
                            patch.object(module, "TestCompletionModal") as modal, \
                            patch.object(module, "generator_control"), \
                            patch.object(module.QMessageBox, "warning") as warning:
                        if module is full_test_screen:
                            with patch.object(module, "remove_apx_recovery_hooks"), \
                                    patch.object(module, "remove_relay_hooks"):
                                screen_type._finish_test_completion(screen)
                        else:
                            screen_type._finish_test_completion(screen)

                    modal.assert_not_called()
                    warning.assert_called_once()
                    if failed_stage == "write":
                        finalize.assert_called_once_with()
                        rename.assert_not_called()
                    elif failed_stage == "finalize":
                        rename.assert_not_called()

    def test_cleanup_failure_is_separate_and_blocks_normal_report_publication(self):
        for screen_type, module in (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        ):
            with self.subTest(screen=screen_type.__name__):
                screen = self._completion_screen()
                screen._completion_cleanup_success = False
                with patch.object(module, "get_report_test_result", return_value="PASS") as read_result, \
                        patch.object(module, "write_excel") as write, \
                        patch.object(module, "finalize_report", return_value=True), \
                        patch.object(module, "rename_report") as rename, \
                        patch.object(module, "TestCompletionModal") as modal, \
                        patch.object(module, "generator_control"), \
                        patch.object(module.QMessageBox, "warning") as warning:
                    if module is full_test_screen:
                        with patch.object(module, "remove_apx_recovery_hooks"), \
                                patch.object(module, "remove_relay_hooks"):
                            screen_type._finish_test_completion(screen)
                    else:
                        screen_type._finish_test_completion(screen)
                self.assertEqual(screen.hardware_safety_status, "FAIL")
                self.assertEqual(screen.test_result, "PASS")
                self.assertEqual(screen.report_finalization_status, "BLOCKED_HARDWARE_SAFETY")
                read_result.assert_called_once_with()
                write.assert_not_called()
                rename.assert_not_called()
                modal.assert_not_called()
                warning.assert_called_once()

    def test_no_recorded_result_is_not_published_as_pass_or_fail_for_both_screens(self):
        for screen_type, module in (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        ):
            with self.subTest(screen=screen_type.__name__):
                screen = self._completion_screen()
                with patch.object(module, "get_report_test_result", return_value=None), \
                        patch.object(module, "write_excel") as write, \
                        patch.object(module, "finalize_report", return_value=True), \
                        patch.object(module, "rename_report") as rename, \
                        patch.object(module, "TestCompletionModal") as modal, \
                        patch.object(module, "generator_control"), \
                        patch.object(module.QMessageBox, "warning") as warning:
                    if module is full_test_screen:
                        with patch.object(module, "remove_apx_recovery_hooks"), \
                                patch.object(module, "remove_relay_hooks"):
                            screen_type._finish_test_completion(screen)
                    else:
                        screen_type._finish_test_completion(screen)

                self.assertIsNone(screen.test_result)
                self.assertEqual(screen.report_finalization_status, "NO_TEST_RESULT")
                write.assert_not_called()
                rename.assert_not_called()
                modal.assert_not_called()
                warning.assert_called_once()
                self.assertEqual(warning.call_args.args[1], "No Final Test Result")
                self.assertIn("No final measurement result was recorded", warning.call_args.args[2])

    def test_normal_completion_clears_logs_after_report_modal_and_ui_cleanup(self):
        for screen_type, module in (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        ):
            with self.subTest(screen=screen_type.__name__):
                events = []
                screen = self._completion_screen()
                screen.unlock_configuration = MagicMock(side_effect=lambda: events.append("unlock"))
                screen.log_text.clear = MagicMock(side_effect=lambda: events.append("clear"))
                with patch.object(module, "get_report_test_result", return_value="PASS"), \
                        patch.object(module, "write_excel", side_effect=lambda *_: events.append("write") or True), \
                        patch.object(module, "finalize_report", side_effect=lambda: events.append("finalize") or True), \
                        patch.object(module, "rename_report", side_effect=lambda name: events.append("rename") or f"{name}.xlsx"), \
                        patch.object(module, "TestCompletionModal") as modal, \
                        patch.object(module, "generator_control", side_effect=lambda *_args, **_kwargs: events.append("apx")):
                    modal.return_value.exec_.side_effect = lambda: events.append("modal")
                    if module is full_test_screen:
                        with patch.object(module, "remove_apx_recovery_hooks"), \
                                patch.object(module, "remove_relay_hooks"):
                            screen_type._finish_test_completion(screen)
                    else:
                        screen_type._finish_test_completion(screen)
                self.assertEqual(events[-2:], ["unlock", "clear"])
                self.assertLess(events.index("finalize"), events.index("modal"))
                self.assertEqual(events.count("clear"), 1)

    def test_abort_internal_does_not_finalize_report_again(self):
        for screen_type, module in (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        ):
            with self.subTest(screen=screen_type.__name__):
                screen = self._screen(screen_type, module)
                with patch.object(module, "finalize_report") as finalize, \
                        patch.object(module, "get_apx", return_value=object()), \
                        patch.object(module, "generator_control", return_value=True), \
                        patch.object(module.STM32RelayController, "send_with_retry", return_value=True), \
                        patch.object(module, "remove_tuning_hooks"), \
                        patch.object(module.RelayStateTracker, "clear"), \
                        patch.object(module.time, "sleep"), \
                        patch.object(module, "remove_apx_recovery_hooks", create=True), \
                        patch.object(module, "remove_relay_hooks", create=True):
                    screen_type.abort_test_internal(
                        screen, reset_relays=True, user_abort_sequence=True,
                    )
                    initial_event_count = len(screen._events)
                    screen_type.abort_test_internal(
                        screen, reset_relays=True, user_abort_sequence=True,
                    )
                    self.assertEqual(len(screen._events), initial_event_count)
                finalize.assert_not_called()

    def test_discard_removes_only_uncommitted_active_report(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output_dir = Path(temp_dir)
            report = output_dir / "test_report_N200_01.xlsx"
            report.write_bytes(b"mock workbook")
            active_file = output_dir / "active_report_path.txt"
            active_file.write_text(str(report))
            with patch.object(excel_logger, "TEST_REPORT_OUTPUT_DIR", output_dir), \
                    patch.object(excel_logger, "ACTIVE_FILE", active_file), \
                    patch.object(excel_logger, "CURRENT_REPORT_PATH", str(report)):
                self.assertTrue(excel_logger.discard_active_report())
                self.assertFalse(report.exists())
                self.assertFalse(active_file.exists())

            committed = output_dir / "ABORT_N200_STBX_SN_ABORTED.xlsx"
            committed.write_bytes(b"committed")
            active_file.write_text(str(committed))
            with patch.object(excel_logger, "TEST_REPORT_OUTPUT_DIR", output_dir), \
                    patch.object(excel_logger, "ACTIVE_FILE", active_file), \
                    patch.object(excel_logger, "CURRENT_REPORT_PATH", str(committed)):
                self.assertFalse(excel_logger.discard_active_report())
                self.assertTrue(committed.exists())


if __name__ == "__main__":
    unittest.main()
