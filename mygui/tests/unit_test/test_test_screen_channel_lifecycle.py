"""Hardware-free PSU channel and navigation lifecycle regressions."""

import ast
import threading
import unittest
from types import MethodType
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import MethodType
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from devices import apx_analyzer
from devices.instrument_registry import InstrumentRegistry
from screens.test_selection_screen import TestSelectionScreen
from screens import full_test_screen, single_test_interface
from tests.unit_test.source_reading import read_python_source
from tests import jb_seq, jb_seq_s


class TestScreenChannelLifecycleTests(unittest.TestCase):
    CASES = (
        (single_test_interface, single_test_interface.SingleTestScreen),
        (full_test_screen, full_test_screen.FullTestScreen),
    )

    def test_single_abort_waits_for_test_workers_before_psu_cleanup(self):
        events = []

        class ActiveWorker:
            def isRunning(self):
                return True

            def wait(self, _timeout_ms=None):
                events.append("WORKER STOPPED")
                return True

        screen = SimpleNamespace(
            _user_abort_cleanup_done=False,
            _user_abort_cleanup_active=False,
            abort_event=threading.Event(),
            psu_thread=ActiveWorker(), init_thread=ActiveWorker(),
            _reconnect_generation=0,
            _cancel_inspection_pause=lambda: None,
            _abort_shutdown_psu_ch1_ch2=lambda *_args, **_kwargs:
                events.append("CH1/CH2 OFF VERIFIED") or True,
            _skip_relay_reset_on_abort=False,
            log_signal=SimpleNamespace(emit=lambda *_args: None),
            unfreeze_psu_front_panel=lambda: None,
            psu_send_command=lambda _command: None,
            channel_ocp_limits={}, _ocp_tripped_channels=set(),
            test_running=True, operator_event=threading.Event(),
            _psu_ready_event=threading.Event(),
            stop_voltage_monitoring=lambda: None,
            device_listeners=[],
            ui_reset_after_abort_signal=SimpleNamespace(emit=lambda: None),
            _disconnect_done=False, _psu_error_handled=False,
            _disconnect_in_progress=False, _reconnect_in_progress=False,
            _reconnect_event=threading.Event(), _awaiting_reconnect_ack=False,
        )

        with patch.object(single_test_interface, "_turn_off_apx_generator_for_cleanup", return_value=True), \
             patch.object(single_test_interface, "remove_tuning_hooks"), \
             patch.object(single_test_interface.RelayStateTracker, "clear"):
            single_test_interface.SingleTestScreen.abort_test_internal(
                screen, reset_relays=False, user_abort_sequence=True,
            )

        self.assertEqual(events, [
            "WORKER STOPPED", "WORKER STOPPED", "CH1/CH2 OFF VERIFIED",
        ])
        self.assertTrue(screen.abort_event.is_set())

    def test_completion_shutdown_orders_ch1_then_ch2_and_preserves_single_ch3(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                events = []
                instrument = MagicMock()
                instrument.write.side_effect = lambda command: events.append(command)
                instrument.query.side_effect = lambda command: events.append(f"QUERY {command}") or "OFF"
                owner = SimpleNamespace(psu_inst=instrument, psu_lock=threading.RLock())
                screen = SimpleNamespace(
                    init_thread=None, psu_thread=None, psu_owner=owner,
                    psu_inst=instrument, psu_lock=owner.psu_lock, device_listeners=[],
                    log_signal=SimpleNamespace(emit=lambda *_args: None),
                    stop_voltage_monitoring=lambda wait_for_exit=False: events.append("STOP MONITOR"),
                    unfreeze_psu_front_panel=lambda: events.append("UNLOCK PSU"),
                    psu_send_command=lambda command: events.append(f"PSU {command}"),
                )
                screen._psu_transaction = screen_type._psu_transaction.__get__(screen)
                screen._abort_shutdown_psu_ch1_ch2 = lambda stage, command_off=True, **kwargs: screen_type._abort_shutdown_psu_ch1_ch2(
                    screen, stage, command_off=command_off, **kwargs,
                )
                worker = module.CompletionCleanupThread(screen)
                result = []
                worker.cleanup_done.connect(lambda ok, error: result.append((ok, error)))
                terminal = StringIO()

                with patch.object(
                    module.STM32RelayController, "send_with_retry",
                    side_effect=lambda *_args: events.append("RELAY RESET") or True,
                ), patch.object(module, "get_apx", return_value=object()), patch.object(
                    module, "generator_control",
                    side_effect=lambda *_args, **_kwargs: events.append("APX OFF") or True,
                ), patch.object(module, "read_generator_state", return_value=False) as apx_readback, patch.object(
                    module, "close_apx",
                    side_effect=lambda: events.append("APX CLOSE") or True,
                ) as close_session:
                    with patch.object(module.QApplication, "instance", return_value=None):
                        worker.run()

                expected = [
                    "STOP MONITOR", ":OUTP CH1,OFF", ":OUTP CH2,OFF",
                    "APX OFF",
                    "RELAY RESET",
                ]
                expected.extend(["UNLOCK PSU", "PSU *CLS", "PSU SYST:LOC"])
                self.assertEqual(events, expected)
                self.assertEqual(result, [(True, "")])
                apx_readback.assert_not_called()
                self.assertEqual(
                    sum("RELAY RESET" in event for event in events), 1,
                )
                if module is full_test_screen:
                    self.assertNotIn("INST:NSEL 3", events)
                close_session.assert_not_called()

    def test_completion_off_write_failure_skips_relay_reset_and_reports_failure(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                events = []
                instrument = MagicMock()
                def write(command):
                    events.append(command)
                    if command == ":OUTP CH1,OFF":
                        raise OSError("CH1 write failed")
                instrument.write.side_effect = write
                owner = SimpleNamespace(psu_inst=instrument, psu_lock=threading.RLock())
                screen = SimpleNamespace(
                    init_thread=None, psu_thread=None, psu_owner=owner,
                    psu_inst=instrument, psu_lock=owner.psu_lock, device_listeners=[],
                    log_signal=SimpleNamespace(emit=lambda *_args: None),
                    stop_voltage_monitoring=lambda wait_for_exit=False: None,
                    unfreeze_psu_front_panel=lambda: None,
                    psu_send_command=lambda _command: None,
                )
                screen._psu_transaction = screen_type._psu_transaction.__get__(screen)
                screen._abort_shutdown_psu_ch1_ch2 = lambda stage, command_off=True, **kwargs: screen_type._abort_shutdown_psu_ch1_ch2(
                    screen, stage, command_off=command_off, **kwargs,
                )
                worker = module.CompletionCleanupThread(screen)
                result = []
                worker.cleanup_done.connect(lambda ok, error: result.append((ok, error)))
                with patch.object(
                    module.STM32RelayController, "send_with_retry",
                    side_effect=lambda *_args: events.append("RELAY RESET") or True,
                ), patch.object(module, "get_apx", return_value=object()), \
                     patch.object(module, "generator_control", return_value=True), \
                     patch.object(module, "read_generator_state", return_value=False), \
                     patch.object(module, "close_apx") as close_session:
                    with patch.object(module.QApplication, "instance", return_value=None):
                        worker.run()
                self.assertEqual(result[0][0], False)
                self.assertNotIn("RELAY RESET", events)
                self.assertEqual(events.count(":OUTP CH1,OFF"), 1)
                # With no targeted replacement context available, the current
                # handle is retained for the remaining ordered CH2 attempt;
                # CH1 remains failed so relay reset cannot proceed.
                self.assertEqual(events.count(":OUTP CH2,OFF"), 1)
                instrument.query.assert_not_called()
                self.assertNotIn("INST:NSEL 3", events)
                close_session.assert_not_called()

    def test_completion_relay_reset_exception_is_reported_and_cleanup_continues(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                events = []
                instrument = MagicMock()
                instrument.write.side_effect = lambda command: events.append(command)
                instrument.query.side_effect = lambda command: events.append(f"QUERY {command}") or "OFF"
                log_messages = []
                owner = SimpleNamespace(psu_inst=instrument, psu_lock=threading.RLock())
                screen = SimpleNamespace(
                    init_thread=None, psu_thread=None, psu_owner=owner,
                    psu_inst=instrument, psu_lock=owner.psu_lock, device_listeners=[],
                    log_signal=SimpleNamespace(
                        emit=lambda message, error=False: log_messages.append((message, error))
                    ),
                    stop_voltage_monitoring=lambda wait_for_exit=False: events.append("STOP MONITOR"),
                    unfreeze_psu_front_panel=lambda: events.append("UNLOCK PSU"),
                    psu_send_command=lambda command: events.append(f"PSU {command}"),
                )
                screen._psu_transaction = screen_type._psu_transaction.__get__(screen)
                screen._abort_shutdown_psu_ch1_ch2 = lambda stage, command_off=True, **kwargs: screen_type._abort_shutdown_psu_ch1_ch2(
                    screen, stage, command_off=command_off, **kwargs,
                )
                worker = module.CompletionCleanupThread(screen)
                result = []
                worker.cleanup_done.connect(lambda ok, error: result.append((ok, error)))
                terminal = StringIO()

                with patch.object(
                    module.STM32RelayController, "send_with_retry",
                    side_effect=RuntimeError("relay transport error"),
                ) as reset, patch.object(module, "get_apx", return_value=object()), \
                     patch.object(module, "generator_control", return_value=True), \
                     patch.object(module, "read_generator_state", return_value=False), \
                     patch.object(module, "close_apx") as close_session, redirect_stdout(terminal):
                    with patch.object(module.QApplication, "instance", return_value=None):
                        worker.run()

                reset.assert_called_once()
                expected_error = (
                    "PSU CH1/CH2 OFF command, APx generator OFF, or relay reset failed"
                )
                self.assertEqual(result, [(False, expected_error)])
                self.assertIn("UNLOCK PSU", events)
                self.assertIn("RuntimeError: relay transport error", terminal.getvalue())
                close_session.assert_not_called()

    def test_completion_generator_off_failure_is_reported_and_skips_reset(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                events = []
                instrument = MagicMock()
                instrument.write.side_effect = lambda command: events.append(command)
                instrument.query.side_effect = lambda _command: "OFF"
                log_messages = []
                owner = SimpleNamespace(psu_inst=instrument, psu_lock=threading.RLock())
                screen = SimpleNamespace(
                    init_thread=None, psu_thread=None, psu_owner=owner,
                    psu_inst=instrument, psu_lock=owner.psu_lock, device_listeners=[],
                    log_signal=SimpleNamespace(
                        emit=lambda message, error=False: log_messages.append((message, error))
                    ),
                    stop_voltage_monitoring=lambda wait_for_exit=False: None,
                    unfreeze_psu_front_panel=lambda: events.append("UNLOCK PSU"),
                    psu_send_command=lambda command: events.append(f"PSU {command}"),
                )
                screen._psu_transaction = screen_type._psu_transaction.__get__(screen)
                screen._abort_shutdown_psu_ch1_ch2 = lambda stage, command_off=True, **kwargs: screen_type._abort_shutdown_psu_ch1_ch2(
                    screen, stage, command_off=command_off, **kwargs,
                )
                worker = module.CompletionCleanupThread(screen)
                result = []
                worker.cleanup_done.connect(lambda ok, error: result.append((ok, error)))
                terminal = StringIO()
                with patch.object(
                    module.STM32RelayController, "send_with_retry",
                    side_effect=lambda *_args: events.append("RELAY RESET") or True,
                ) as reset, patch.object(module, "get_apx", return_value=object()), patch.object(
                    module, "generator_control",
                    side_effect=RuntimeError("generator OFF failed"),
                ), patch.object(module, "close_apx") as close_session, redirect_stdout(terminal):
                    with patch.object(module.QApplication, "instance", return_value=None):
                        worker.run()
                reset.assert_not_called()
                close_session.assert_not_called()
                self.assertNotIn("RELAY RESET", events)
                self.assertEqual(result[0][0], False)
                self.assertTrue(any("APx generator OFF command failed." == m and e for m, e in log_messages))
                self.assertIn("APx generator OFF raised RuntimeError", terminal.getvalue())

    def test_generator_cleanup_turns_output_off_without_releasing_apx_session(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                generator = SimpleNamespace(AutoOn=True, On=True)
                session = SimpleNamespace(
                    Version=SimpleNamespace(SoftwareVersion="test"), IsDemoMode=False,
                    BenchMode=SimpleNamespace(Generator=generator),
                )
                screen = SimpleNamespace(
                    log_signal=SimpleNamespace(emit=lambda *_args: None),
                )
                with patch.object(apx_analyzer, "apx", session), patch.object(
                    module, "get_apx", return_value=session
                ), patch.object(module, "close_apx") as close_session:
                    self.assertTrue(module._turn_off_apx_generator_for_cleanup(screen, "abort cleanup"))
                    self.assertIs(apx_analyzer.apx, session)
                    self.assertFalse(generator.AutoOn)
                    self.assertFalse(generator.On)
                    close_session.assert_not_called()

    def test_back_handler_only_starts_navigation_coordination(self):
        for _module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(
                    test_running=False, _abort_request_in_progress=False,
                    _begin_pending_exit=MagicMock(),
                )
                screen_type.on_back_clicked(screen)
                screen._begin_pending_exit.assert_called_once_with("back")

                screen = SimpleNamespace(
                    _abort_request_in_progress=True, _exit_pending=True,
                    _exit_action="back", _exit_waiting_for_abort=False,
                    _on_exit_finalized=MagicMock(),
                    _start_pending_exit_cleanup=MagicMock(),
                )
                screen_type._on_abort_workers_stopped(screen, True, "")
                screen._on_exit_finalized.assert_called_once_with("back", True, "")
                screen._start_pending_exit_cleanup.assert_not_called()

    def test_back_navigation_after_completion_and_abort_uses_real_handlers(self):
        """The post-cleanup Back click must start navigation and emit its route."""
        for _module, screen_type in self.CASES:
            for lifecycle in ("completed", "aborted"):
                with self.subTest(screen=screen_type.__name__, lifecycle=lifecycle):
                    begin_exit = MagicMock()
                    screen = SimpleNamespace(
                        test_running=False,
                        _abort_request_in_progress=False,
                        _exit_pending=False,
                        _completion_cleanup_callback_handled=(lifecycle == "completed"),
                        _completion_cleanup_success=True,
                        _abort_report_finished=(lifecycle == "aborted"),
                        _begin_pending_exit=begin_exit,
                    )
                    screen_type.on_back_clicked(screen)
                    begin_exit.assert_called_once_with("back")

                    route = MagicMock()
                    originating_screen = SimpleNamespace(
                        objectName=MagicMock(return_value="origin"),
                        show=MagicMock(), raise_=MagicMock(), activateWindow=MagicMock(),
                        isVisible=MagicMock(return_value=False),
                    )
                    finalized = SimpleNamespace(
                        objectName=MagicMock(return_value="single-test"),
                        _exit_pending=True,
                        _exit_action="back",
                        previous_screen=originating_screen,
                        _exit_cleanup_started=False,
                        _exit_finalizer_started=False,
                        _exit_waiting_for_abort=True,
                        _exit_waiting_for_completion=True,
                        _close_cleanup_failed=False,
                        _abort_request_in_progress=True,
                        hide=MagicMock(),
                        return_to_test_selection=SimpleNamespace(emit=route),
                    )
                    screen_type._on_exit_finalized(finalized, "back", True, "")
                    if screen_type.__name__ == "SingleTestScreen":
                        finalized.hide.assert_called_once_with()
                        originating_screen.show.assert_called_once_with()
                        route.assert_called_once_with()
                    else:
                        route.assert_called_once_with()
                    self.assertFalse(finalized._exit_pending)
                    self.assertFalse(finalized._abort_request_in_progress)
                    self.assertFalse(finalized._exit_waiting_for_abort)
                    self.assertFalse(finalized._exit_waiting_for_completion)

    def test_back_remains_blocked_during_execution_and_active_cleanup(self):
        for module, screen_type in self.CASES:
            # Rejecting the Back-specific prompt leaves the running test alone;
            # during an in-flight exit a second Back click is ignored.
            with self.subTest(screen=screen_type.__name__, stage="execution"):
                screen = SimpleNamespace(
                    test_running=True,
                    _abort_request_in_progress=False,
                    _exit_pending=False,
                    _begin_pending_exit=MagicMock(),
                    abort_test=MagicMock(),
                )
                with patch.object(module.QMessageBox, "question", return_value=module.QMessageBox.No) as prompt:
                    screen_type.on_back_clicked(screen)
                prompt.assert_called_once_with(
                    screen, "Test Running",
                    "A test is currently running. Going back will abort the test. Do you want to continue?",
                    module.QMessageBox.Yes | module.QMessageBox.No, module.QMessageBox.No,
                )
                screen.abort_test.assert_not_called()
                screen._begin_pending_exit.assert_not_called()

            with self.subTest(screen=screen_type.__name__, stage="cleanup"):
                screen = SimpleNamespace(
                    test_running=False,
                    _abort_request_in_progress=False,
                    _exit_pending=True,
                    _exit_action="back",
                )
                screen._begin_pending_exit = MethodType(screen_type._begin_pending_exit, screen)
                screen_type.on_back_clicked(screen)
                self.assertTrue(screen._exit_pending)

    def test_back_yes_navigates_immediately_and_cleanup_does_not_navigate_again(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(
                    test_running=True, _abort_request_in_progress=False,
                    _abort_confirmation_open=False, _exit_pending=False,
                    _completion_cleanup_thread=None, _disconnect_cleanup_thread=None,
                    _abort_pending_event=threading.Event(), abort_event=threading.Event(),
                    operator_event=threading.Event(), _popup_busy=False,
                    _popup_queue_lock=threading.RLock(), _popup_queue=["pending"],
                    _reconnect_generation=0, _psu_shutdown_in_progress=False,
                    _hide_popups_for_abort=MagicMock(return_value=[]),
                    _cancel_inspection_pause=MagicMock(),
                    _force_close_all_dialogs=MagicMock(),
                    _launch_abort_wait_coordinator=MagicMock(),
                    _trigger_queue_signal=SimpleNamespace(emit=MagicMock()),
                    log_signal=SimpleNamespace(emit=MagicMock()),
                    start_btn=MagicMock(), abort_btn=MagicMock(), back_btn=MagicMock(),
                    previous_screen=None,
                    return_to_test_selection=SimpleNamespace(emit=MagicMock()),
                )
                screen.abort_test = MethodType(screen_type.abort_test, screen)
                app = SimpleNamespace(
                    current_screen=screen,
                    show_test_selection=MagicMock(),
                )
                with patch.object(module.QMessageBox, "question", return_value=module.QMessageBox.Yes), \
                     patch.object(module, "AbortTestConfirmationPopup") as abort_prompt, \
                     patch.object(module.QApplication, "instance", return_value=app):
                    screen_type.on_back_clicked(screen)
                    # Repeated Back during cleanup cannot navigate twice.
                    screen_type.on_back_clicked(screen)

                abort_prompt.assert_not_called()
                self.assertTrue(screen.abort_event.is_set())
                self.assertTrue(screen._abort_request_in_progress)
                self.assertFalse(screen._back_navigation_after_abort)
                self.assertTrue(screen._terminal_back_navigation_emitted)
                app.show_test_selection.assert_called_once_with(source_screen=screen)
                screen._launch_abort_wait_coordinator.assert_called_once_with()

                def finished_screen(cleanup_ok):
                    return SimpleNamespace(
                        _abort_report_request=None, _abort_discard_pending=False,
                        _popup_queue_lock=threading.RLock(), _popup_queue=[],
                        _popup_busy=False, _abort_psu_off_results={1: cleanup_ok, 2: cleanup_ok},
                        _abort_apx_shutdown_ok=cleanup_ok,
                        _abort_relay_reset_result="success" if cleanup_ok else "failed",
                        _abort_worker=SimpleNamespace(error=None), _exit_pending=False,
                        _back_navigation_after_abort=False,
                        _exit_finalized=MagicMock(), _on_exit_finalized=MagicMock(),
                        _abort_request_in_progress=True,
                        start_btn=MagicMock(), abort_btn=MagicMock(), back_btn=MagicMock(),
                        log_signal=SimpleNamespace(emit=MagicMock()),
                        logs_history=[], log_text=MagicMock(),
                    )

                successful = finished_screen(True)
                with redirect_stdout(StringIO()):
                    screen_type._on_abort_finished(successful)
                successful._on_exit_finalized.assert_not_called()
                self.assertFalse(successful._back_navigation_after_abort)

                failed = finished_screen(False)
                with redirect_stdout(StringIO()):
                    screen_type._on_abort_finished(failed)
                failed._on_exit_finalized.assert_not_called()
                self.assertFalse(failed._back_navigation_after_abort)

    def test_start_test_has_no_screen_level_relay_reset_and_preserves_ch3(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                path = Path(module.__file__)
                tree = ast.parse(read_python_source(path))
                cls = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                           and node.name == screen_type.__name__)
                start = next(node for node in cls.body if isinstance(node, ast.FunctionDef)
                             and node.name == "start_test")
                calls = [node for node in ast.walk(start) if isinstance(node, ast.Call)]
                reset_calls = [
                    node for node in calls
                    if isinstance(node.func, ast.Attribute)
                    and node.func.attr == "send_with_retry"
                    and any(isinstance(child, ast.Attribute)
                            and child.attr == "set_default_states" for child in ast.walk(node))
                ]
                self.assertEqual(reset_calls, [], "start_test must not reset relays")

                # Startup hardware I/O is performed by the asynchronous
                # preparation helper, not synchronously in the button handler.
                prepare = next(node for node in cls.body if isinstance(node, ast.FunctionDef)
                               and node.name == "_prepare_startup_hardware")
                prepare_calls = [node for node in ast.walk(prepare) if isinstance(node, ast.Call)]
                for operation in ("find_psu", "ensure_dmm_connected", "discover_and_connect"):
                    self.assertTrue(any(
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr == operation for node in prepare_calls
                    ), operation)
                ch3_method = prepare
                if module is full_test_screen:
                    ch3_method = next(node for node in cls.body if isinstance(node, ast.FunctionDef)
                                      and node.name == "_ensure_startup_ch3")
                string_constants = [node.value for node in ast.walk(ch3_method)
                                    if isinstance(node, ast.Constant) and isinstance(node.value, str)]
                self.assertNotIn("OUTP OFF", string_constants)
                self.assertIn("OUTP? CH3", string_constants)
                self.assertIn("OUTP CH3,ON", string_constants)

                # The NORM/STBY phase reset remains. Final teardown delegates
                # to CompletionCleanupThread, which performs the sole final reset.
                method_names = {node.name: node for node in cls.body
                                if isinstance(node, ast.FunctionDef)}
                phase_method = method_names.get("_operator_gate_stby")
                teardown_method = method_names.get("_teardown_no_jb")
                self.assertIsNotNone(phase_method, "_operator_gate_stby")
                self.assertIsNotNone(teardown_method, "_teardown_no_jb")
                self.assertTrue(any(
                    isinstance(node, ast.Attribute)
                    and node.attr == "set_default_states" for node in ast.walk(phase_method)
                ), "NORM/STBY transition reset must remain")
                self.assertFalse(any(
                        isinstance(node, ast.Attribute)
                        and node.attr == "set_default_states" for node in ast.walk(teardown_method)
                    ), "teardown must not duplicate the final completion reset")

    def test_teardown_has_no_relay_reset_and_preserves_abort_cleanup_path(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                events = []
                screen = SimpleNamespace(
                    check_abort=lambda: events.append("ABORT CHECK"),
                    log_signal=SimpleNamespace(emit=lambda message, *_args: events.append(message)),
                    unfreeze_psu_front_panel=lambda: events.append("UNFREEZE PSU"),
                    inspection_checkpoint=lambda: events.append("CHECKPOINT"),
                    completion_signal=SimpleNamespace(emit=lambda: events.append("COMPLETION")),
                )
                with patch.object(module.time, "sleep"), patch.object(
                    module.STM32RelayController, "send_with_retry",
                    side_effect=lambda *_args: events.append("RELAY RESET") or True,
                ) as reset:
                    screen_type._teardown_no_jb(screen)
                reset.assert_not_called()
                self.assertNotIn("RELAY RESET", events)
                self.assertEqual(events[-1], "COMPLETION")

    def test_back_navigation_does_not_start_psu_or_relay_cleanup(self):
        for _module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(
                    _exit_pending=True, _exit_action="back",
                    _exit_waiting_for_abort=True, _exit_cleanup_started=False,
                    _abort_request_in_progress=True, _on_exit_finalized=MagicMock(),
                    _abort_worker=None,
                )
                screen_type._start_pending_exit_cleanup(screen)
                screen._on_exit_finalized.assert_called_once_with("back", True, "")
                self.assertFalse(screen._exit_cleanup_started)
                self.assertFalse(screen._abort_request_in_progress)
                self.assertIsNone(screen._abort_worker)

    def test_borrowed_psu_session_and_lock_are_authoritative_for_both_test_screens(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                lock = threading.RLock()
                owner = SimpleNamespace(
                    psu_inst=object(), psu_lock=lock,
                    resource_managers={"psu": object()},
                )
                owner.publish_psu_session = MagicMock(
                    side_effect=lambda handle, _source: setattr(owner, "psu_inst", handle)
                )
                screen = SimpleNamespace(
                    psu_owner=owner, psu_lock=lock, psu_inst=owner.psu_inst,
                )
                replacement = object()

                screen_type._adopt_psu_session(screen, replacement)

                self.assertIs(screen.psu_inst, replacement)
                self.assertIs(owner.psu_inst, replacement)
                reconnect_source = (
                    "Single Test reconnect" if screen_type is single_test_interface.SingleTestScreen
                    else "Full Test reconnect"
                )
                owner.publish_psu_session.assert_called_once_with(
                    replacement, reconnect_source,
                )

    def test_back_cleanup_joins_worker_before_preserving_borrowed_session(self):
        for _module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                handle = MagicMock()
                owner = SimpleNamespace(psu_inst=handle, psu_lock=threading.RLock())
                worker = SimpleNamespace(isRunning=MagicMock(return_value=True))
                events = []

                def join_worker(thread, _label):
                    if thread is None:
                        return
                    events.append("worker joined")
                    thread.isRunning.return_value = False

                screen = SimpleNamespace(
                    abort_event=threading.Event(), _cancel_inspection_pause=None,
                    _psu_shutdown_in_progress=False, _reconnect_generation=0,
                    operator_event=threading.Event(), _psu_ready_event=threading.Event(),
                    _force_close_all_dialogs=MagicMock(), psu_thread=worker,
                    init_thread=None, _stop_worker_thread=join_worker,
                    abort_test_internal=MagicMock(), device_listeners=[],
                    psu_inst=handle, psu_owner=owner, psu_lock=owner.psu_lock,
                    osc_conn=None, rm=object(), stop_voltage_monitoring=MagicMock(),
                )

                screen_type._cleanup_session(screen, reset_relays=False)

                self.assertEqual(events, ["worker joined"])
                handle.close.assert_not_called()
                self.assertIs(owner.psu_inst, handle)

    def test_back_then_disconnect_closes_owner_session_after_verified_shutdown(self):
        # Models each requested route with mocked test screen ownership and the
        # real Test Selection disconnect transaction. Back navigation must
        # leave the owner's handle alive for the later all-channel shutdown.
        for module, screen_type in self.CASES:
            for route in ("Back", "Abort then Back"):
                with self.subTest(screen=screen_type.__name__, route=route):
                    handle = MagicMock()
                    handle.resource_name = "USB::RIGOL::DP832"
                    handle.query.side_effect = [
                        "OFF",
                    ]
                    owner = SimpleNamespace(
                        psu_inst=handle, psu_lock=threading.RLock(),
                        psu_connection=handle.resource_name,
                        psu_session=SimpleNamespace(
                            handle=handle, resource_name=handle.resource_name,
                            resource_manager=MagicMock(), connected=True,
                            io_lock=None,
                        ),
                        resource_managers={"psu": MagicMock()},
                        device_status={"PSU (Power Supply)": True, "Microcontroller": True},
                    )
                    owner.psu_session.io_lock = owner.psu_lock
                    disconnect = SimpleNamespace(
                        connection_worker=owner, device_monitor=None,
                        _disconnect_diagnostic="",
                    )
                    disconnect.perform_disconnect_handshake = MethodType(
                        TestSelectionScreen.perform_disconnect_handshake, disconnect
                    )
                    disconnect._set_disconnect_state_disconnected = MethodType(
                        TestSelectionScreen._set_disconnect_state_disconnected, disconnect
                    )

                    exit_state = SimpleNamespace(
                        _exit_pending=True, _exit_action="back",
                        _exit_cleanup_started=False, _exit_finalizer_started=False,
                        _close_cleanup_failed=False, _abort_request_in_progress=True,
                        _monitor_paused_for_test=False, device_monitor=None,
                        previous_screen=MagicMock(), hide=MagicMock(),
                        return_to_test_selection=SimpleNamespace(emit=MagicMock()),
                    )
                    screen_type._on_exit_finalized(exit_state, "back", True, "")
                    self.assertFalse(exit_state._exit_pending)
                    self.assertIs(owner.psu_inst, handle)

                    self.assertTrue(disconnect.perform_disconnect_handshake())
                    handle.close.assert_called_once_with()
                    self.assertIsNone(owner.psu_inst)
                    self.assertEqual(handle.query.call_args_list, [
                        unittest.mock.call("OUTP? CH3"),
                    ])
                    calls = handle.mock_calls
                    close_index = calls.index(unittest.mock.call.close())
                    readback_indexes = [
                        index for index, item in enumerate(calls)
                        if item == unittest.mock.call.query("OUTP? CH3")
                    ]
                    self.assertEqual(len(readback_indexes), 1)
                    self.assertTrue(all(index < close_index for index in readback_indexes))

    def test_disconnect_success_leaves_monitor_quiesced_against_ch3_recovery(self):
        handle = MagicMock()
        handle.resource_name = "USB::RIGOL::DP832"
        handle.query.side_effect = ["OFF"]
        screen = SimpleNamespace(
            connection_worker=SimpleNamespace(
                psu_inst=handle, psu_connection=handle.resource_name,
                psu_lock=threading.RLock(),
                psu_session=SimpleNamespace(
                    handle=handle, resource_name=handle.resource_name,
                    resource_manager=MagicMock(), connected=True,
                ),
                resource_managers={"psu": MagicMock()},
                device_status={"PSU (Power Supply)": True, "Microcontroller": True},
            ),
            _disconnect_diagnostic="",
        )
        screen.connection_worker.psu_session.io_lock = screen.connection_worker.psu_lock
        monitor = SimpleNamespace(
            registry=InstrumentRegistry(), _psu_lock=screen.connection_worker.psu_lock,
            _worker=None, pause_for_self_test=MagicMock(return_value=True),
            resume_after_self_test=MagicMock(),
            _try_reconnect_psu=MagicMock(), _try_reconnect_stm32=MagicMock(),
        )
        monitor.registry.publish(
            "psu", handle, resource_name=handle.resource_name,
            resource_manager=screen.connection_worker.resource_managers["psu"],
            io_lock=monitor._psu_lock,
        )
        screen.device_monitor = monitor
        screen.perform_disconnect_handshake = MethodType(
            TestSelectionScreen.perform_disconnect_handshake, screen
        )
        screen._set_disconnect_state_disconnected = MethodType(
            TestSelectionScreen._set_disconnect_state_disconnected, screen
        )

        self.assertTrue(screen.perform_disconnect_handshake())
        monitor.pause_for_self_test.assert_called_once_with()
        monitor.resume_after_self_test.assert_not_called()
        monitor._try_reconnect_psu.assert_not_called()
        monitor._try_reconnect_stm32.assert_not_called()


    def test_junction_box_relay_reset_retains_apx_after_generator_off(self):
        for sequence in (jb_seq, jb_seq_s):
            with self.subTest(sequence=sequence.__name__):
                messages = []
                events = []
                screen = SimpleNamespace(
                    psu_inst=object(), psu_lock=threading.Lock(), check_abort=MagicMock(),
                    log_signal=SimpleNamespace(emit=lambda *args: messages.append(args)),
                )
                apx_module = __import__("devices.apx_analyzer", fromlist=["apx"])
                generator = SimpleNamespace(AutoOn=True, On=True)
                session = SimpleNamespace(BenchMode=SimpleNamespace(Generator=generator))
                old_apx = apx_module.apx
                try:
                    apx_module.apx = session
                    with patch.object(sequence, "ensure_psu_channel_off", return_value=True), \
                         patch.object(sequence.STM32RelayController, "send_with_retry",
                                      side_effect=lambda *_: events.append("RELAY RESET") or True), \
                         patch.object(apx_module, "generator_control",
                                      side_effect=lambda *_a, **_kw: setattr(generator, "On", False) or events.append("GENERATOR OFF") or False), \
                         patch.object(apx_module, "read_generator_state",
                                      side_effect=lambda: generator.On), \
                         patch.object(apx_module, "close_apx") as close_apx, \
                         patch.object(sequence.time, "sleep"):
                        sequence._relay_reset(screen)
                    self.assertEqual(events, ["GENERATOR OFF", "RELAY RESET"])
                    self.assertFalse(generator.On)
                    self.assertIs(apx_module.apx, session)
                    close_apx.assert_not_called()
                finally:
                    apx_module.apx = old_apx

    def test_junction_box_relay_command_failure_is_reported_after_generator_off(self):
        for sequence in (jb_seq, jb_seq_s):
            with self.subTest(sequence=sequence.__name__):
                messages = []
                screen = SimpleNamespace(
                    psu_inst=object(), psu_lock=threading.Lock(), check_abort=MagicMock(),
                    log_signal=SimpleNamespace(emit=lambda *args: messages.append(args)),
                )
                with patch.object(sequence, "ensure_psu_channel_off", return_value=True), \
                     patch.object(sequence, "STM32RelayController") as relay, \
                     patch.object(sequence, "ensure_apx_generator_off_for_relay_reset", return_value=True) as apx_shutdown:
                    relay.send_with_retry.return_value = False
                    with self.assertRaisesRegex(RuntimeError, "Relay default-state reset failed"):
                        sequence._relay_reset(screen)
                    self.assertTrue(any("ERROR: Failed to set all relays" in m and error for m, error in messages))
                    apx_shutdown.assert_called_once_with(screen)

    def test_apx_cleanup_requires_generator_off_readback(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(log_signal=SimpleNamespace(emit=MagicMock()))
                with patch.object(module, "get_apx", return_value=object()), \
                     patch.object(module, "generator_control", return_value=True) as command, \
                     patch.object(module, "read_generator_state", return_value=False) as readback:
                    self.assertTrue(module._turn_off_apx_generator_for_cleanup(screen, "abort cleanup"))
                command.assert_called_once_with(screen, state="off")
                readback.assert_called_once_with()

    def test_apx_cleanup_explicit_command_failure_is_not_success(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(log_signal=SimpleNamespace(emit=MagicMock()))
                with patch.object(module, "get_apx", return_value=object()), \
                     patch.object(module, "generator_control", return_value=False), \
                     patch.object(module, "read_generator_state") as readback:
                    self.assertFalse(module._turn_off_apx_generator_for_cleanup(screen, "abort cleanup"))
                readback.assert_not_called()
                self.assertEqual(screen.log_signal.emit.call_args.args,
                                 ("APx generator OFF command failed.", True))

    def test_apx_cleanup_readback_still_on_blocks_relay_reset(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(log_signal=SimpleNamespace(emit=MagicMock()))
                with patch.object(module, "get_apx", return_value=object()), \
                     patch.object(module, "generator_control", return_value=True), \
                     patch.object(module, "read_generator_state", return_value=True), \
                     patch.object(module, "_reset_relays_with_diagnostics") as relay_reset:
                    self.assertFalse(module._turn_off_apx_generator_for_cleanup(screen, "abort cleanup"))
                    relay_reset.assert_not_called()

    def test_intermediate_reset_retains_session_after_generator_off_verification(self):
        events = []
        session = object()
        screen = SimpleNamespace(log_signal=SimpleNamespace(emit=MagicMock()))
        old_apx = apx_analyzer.apx
        try:
            apx_analyzer.apx = session

            def command(_screen, state=None):
                events.append(("generator", state))
                return False

            def read_state():
                events.append(("readback",))
                return False

            with patch.object(apx_analyzer, "generator_control", side_effect=command), \
                 patch.object(apx_analyzer, "read_generator_state", side_effect=read_state), \
                 patch.object(apx_analyzer, "close_apx") as close:
                self.assertTrue(apx_analyzer.ensure_apx_generator_off_for_relay_reset(screen))
            self.assertEqual(events, [("generator", "off"), ("readback",)])
            self.assertIs(apx_analyzer.apx, session)
            close.assert_not_called()
        finally:
            apx_analyzer.apx = old_apx

    def test_intermediate_generator_off_failure_preserves_session_and_blocks_reset(self):
        messages = []
        screen = SimpleNamespace(log_signal=SimpleNamespace(emit=lambda *args: messages.append(args)))
        terminal = StringIO()
        old_apx = apx_analyzer.apx
        old_error = apx_analyzer._last_apx_close_error
        try:
            apx_analyzer.apx = object()
            with patch.object(apx_analyzer, "generator_control", return_value=False), \
                 patch.object(apx_analyzer, "read_generator_state", return_value=True), \
                 patch.object(apx_analyzer, "close_apx") as close, \
                 redirect_stdout(terminal):
                with self.assertRaisesRegex(RuntimeError, "OFF was not verified"):
                    apx_analyzer.ensure_apx_generator_off_for_relay_reset(screen)
            close.assert_not_called()
            self.assertIsNotNone(apx_analyzer.apx)
            self.assertEqual(messages, [])
        finally:
            apx_analyzer.apx = old_apx
            apx_analyzer._last_apx_close_error = old_error

    def test_missing_apx_session_fails_cleanup_without_reconnecting(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(
                    is_junction_box_mode=lambda: True,
                    log_signal=SimpleNamespace(emit=MagicMock()),
                )
                with patch.object(module, "get_apx", return_value=None), \
                     patch.object(module, "configure_apx_jb") as configure, \
                     patch.object(module, "generator_control") as generator, \
                     patch.object(module, "read_generator_state") as readback:
                    self.assertFalse(module._turn_off_apx_generator_for_cleanup(screen, "abort cleanup"))
                configure.assert_not_called()
                generator.assert_not_called()
                readback.assert_not_called()
                self.assertEqual(screen.log_signal.emit.call_args.args,
                                 ("APx generator OFF command failed.", True))

    def test_completion_and_exit_requests_share_one_cleanup_owner(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(
                    _completion_cleanup_thread=SimpleNamespace(isRunning=lambda: True),
                    _completion_cleanup_started=False, _abort_request_in_progress=False,
                    _exit_pending=True, _exit_waiting_for_completion=True,
                    _exit_action="back", _completion_cleanup_callback_handled=True,
                    _completion_cleanup_success=True, _on_exit_finalized=MagicMock(),
                    _start_exit_finalization=MagicMock(), _start_pending_exit_cleanup=MagicMock(),
                    log_signal=SimpleNamespace(emit=MagicMock()), test_running=True,
                    _abort_confirmation_open=False,
                    _on_completion_cleanup_done=MagicMock(),
                )
                screen_type.show_test_completion(screen)
                self.assertFalse(screen._completion_cleanup_started)
                screen_type._start_pending_exit_cleanup(screen)
                screen._start_pending_exit_cleanup.assert_not_called()
                screen_type._on_abort_workers_stopped(screen, True, "")
                screen._on_exit_finalized.assert_called_once_with("back", True, "")
                screen._start_exit_finalization.assert_not_called()

                screen._exit_action = "close"
                screen._exit_waiting_for_completion = True
                screen._on_exit_finalized.reset_mock()
                screen_type._on_abort_workers_stopped(screen, True, "")
                screen._start_exit_finalization.assert_called_once()

    def test_abort_does_not_start_while_completion_cleanup_runs(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                cleanup = SimpleNamespace(isRunning=lambda: True)
                screen = SimpleNamespace(
                    test_running=True, _abort_request_in_progress=False,
                    _abort_confirmation_open=False,
                    _completion_cleanup_thread=cleanup,
                    log_signal=SimpleNamespace(emit=MagicMock()),
                )
                with patch.object(module, "AbortTestConfirmationPopup") as confirm:
                    screen_type.abort_test(screen)
                confirm.assert_not_called()

    def test_abort_immediately_cancels_pending_operator_popups_for_both_screens(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(
                    test_running=True, _abort_request_in_progress=False,
                    _abort_confirmation_open=False, _disconnect_cleanup_thread=None,
                    _completion_cleanup_thread=None, _back_abort_confirmation_accepted=False,
                    _back_navigation_after_abort=False,
                    _abort_pending_event=threading.Event(), abort_event=threading.Event(),
                    operator_event=threading.Event(), _popup_busy=True,
                    _popup_queue_lock=threading.RLock(),
                    _popup_queue=[("DMM Recovery", "waiting", None, "retry_abort", None, None)],
                    _reconnect_generation=0, _psu_shutdown_in_progress=False,
                    _cancel_inspection_pause=MagicMock(),
                    _force_close_all_dialogs=MagicMock(),
                    _launch_abort_wait_coordinator=MagicMock(),
                    _trigger_queue_signal=SimpleNamespace(emit=MagicMock()),
                    log_signal=SimpleNamespace(emit=MagicMock()),
                    start_btn=MagicMock(), abort_btn=MagicMock(), back_btn=MagicMock(),
                )
                screen._abort_pending_event.clear()
                screen.abort_test = MethodType(screen_type.abort_test, screen)

                with patch.object(module, "AbortTestConfirmationPopup") as confirm:
                    screen.abort_test()
                    screen.abort_test()  # duplicate clicks cannot launch cleanup twice

                confirm.assert_not_called()
                self.assertTrue(screen.abort_event.is_set())
                self.assertTrue(screen.operator_event.is_set())
                self.assertTrue(screen._abort_pending_event.is_set())
                self.assertTrue(screen._abort_request_in_progress)
                self.assertFalse(screen._popup_busy)
                self.assertEqual(screen._popup_queue, [])
                screen._force_close_all_dialogs.assert_called_once_with()
                screen._launch_abort_wait_coordinator.assert_called_once_with()

    def test_abort_does_not_start_while_disconnect_cleanup_runs(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                disconnect = SimpleNamespace(isRunning=lambda: True)
                screen = SimpleNamespace(
                    test_running=True, _abort_request_in_progress=False,
                    _abort_confirmation_open=False,
                    _disconnect_cleanup_thread=disconnect,
                    _completion_cleanup_thread=None,
                    _abort_worker=None,
                )
                with patch.object(module, "AbortTestConfirmationPopup") as confirm:
                    screen_type.abort_test(screen)
                confirm.assert_not_called()

    def test_abort_cleanup_retry_controls_and_manual_handlers_are_removed(self):
        for module, screen_type in self.CASES:
            with self.subTest(screen=screen_type.__name__):
                source = read_python_source(module.__file__)
                self.assertNotIn('QPushButton("Retry Cleanup")', source)
                self.assertNotIn("cleanup_retry_btn", source)
                self.assertFalse(hasattr(screen_type, "retry_abort_cleanup"))
                self.assertFalse(hasattr(screen_type, "_on_abort_quiesce_retry"))
                self.assertFalse(hasattr(screen_type, "_on_abort_cleanup_recovered"))
                self.assertFalse(hasattr(module, "AbortRecoveryThread"))

    def test_explicit_disconnect_requires_application_shutdown_coordinator(self):
        module = full_test_screen
        screen = SimpleNamespace(
            _abort_request_in_progress=False, _abort_confirmation_open=False,
            log_signal=SimpleNamespace(emit=MagicMock()),
            _safe_shutdown_all_psu_channels=MagicMock(side_effect=AssertionError("GUI blocking shutdown")),
        )
        with patch.object(module.QApplication, "instance", return_value=object()), \
             patch.object(module.QMessageBox, "critical") as critical, \
             patch.object(module, "DisconnectCleanupThread") as worker_type:
            module.FullTestScreen.disconnect_and_return(screen)
        worker_type.assert_not_called()
        screen._safe_shutdown_all_psu_channels.assert_not_called()
        critical.assert_called_once()


if __name__ == "__main__":
    unittest.main()
