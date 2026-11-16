"""Abort checkpoints in APx operator-driven level adjustment loops."""

import threading
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core.test_abort import TestAbortRequested
from devices import apx_analyzer
from screens import full_test_screen, single_test_interface


class _IndexedSignal:
    def __init__(self):
        self.emit = MagicMock()

    def __getitem__(self, _signature):
        return self


class ApxAudibleAbortTests(unittest.TestCase):
    def _screen(self, abort_event):
        return SimpleNamespace(
            abort_event=abort_event,
            operator_event=threading.Event(),
            last_operator_response=None,
            show_popup_signal=_IndexedSignal(),
            update_popup_signal=_IndexedSignal(),
            log_signal=_IndexedSignal(),
            register_test_result=MagicMock(),
        )

    def test_abort_at_zero_generator_level_exits_and_turns_generator_off(self):
        abort_event = threading.Event()
        screen = self._screen(abort_event)
        generator = SimpleNamespace(On=False)
        generator.Levels = SimpleNamespace(
            SetValue=MagicMock(side_effect=lambda *_args: abort_event.set())
        )
        monitor = SimpleNamespace(Enabled=False)
        api = SimpleNamespace(
            BenchMode=SimpleNamespace(Generator=generator),
            AudibleSignalMonitor=monitor,
        )

        with patch.object(apx_analyzer, "get_apx_api", return_value=api), \
             patch.object(apx_analyzer, "_wait_audio_test_abortable", return_value=None):
            with self.assertRaises(TestAbortRequested):
                apx_analyzer.audible_reduce_until_silent(screen, step_uv=1000)

        self.assertFalse(generator.On)
        self.assertFalse(monitor.Enabled)
        self.assertEqual(generator.Levels.SetValue.call_count, 1)
        screen.register_test_result.assert_not_called()

    def test_abort_at_maximum_generator_level_exits_and_turns_generator_off(self):
        abort_event = threading.Event()
        screen = self._screen(abort_event)
        generator = SimpleNamespace(On=False)
        def set_level(*_args):
            abort_event.set()
        generator.Levels = SimpleNamespace(SetValue=MagicMock(side_effect=set_level))
        monitor = SimpleNamespace(Enabled=False)
        api = SimpleNamespace(
            BenchMode=SimpleNamespace(Generator=generator),
            AudibleSignalMonitor=monitor,
        )
        screen._last_silent_threshold_uv = 0.0

        with patch.object(apx_analyzer, "get_apx_api", return_value=api), \
             patch.object(apx_analyzer, "_wait_audio_test_abortable", return_value=None):
            with self.assertRaises(TestAbortRequested):
                apx_analyzer.audible_increase_until_audible(
                    screen, step_uv=10000, max_uv=10000,
                )

        self.assertFalse(generator.On)
        self.assertFalse(monitor.Enabled)
        self.assertEqual(generator.Levels.SetValue.call_count, 1)
        screen.register_test_result.assert_not_called()

    def test_monitor_gain_abort_before_start_issues_no_apx_command(self):
        abort_event = threading.Event()
        abort_event.set()
        screen = self._screen(abort_event)
        generator = SimpleNamespace(On=False)
        api = SimpleNamespace(
            BenchMode=SimpleNamespace(Generator=generator),
            AudibleSignalMonitor=SimpleNamespace(Enabled=False, Gain=None),
        )
        with patch.object(apx_analyzer, "get_apx_api", return_value=api):
            with self.assertRaises(TestAbortRequested):
                apx_analyzer.reduce_monitor_gain_to_x1(screen, "x1")
        self.assertFalse(generator.On)
        screen.show_popup_signal.emit.assert_not_called()
        screen.register_test_result.assert_not_called()

    def test_monitor_gain_abort_between_adjustments_does_not_start_next_gain(self):
        abort_event = threading.Event()
        screen = self._screen(abort_event)
        generator = SimpleNamespace(On=False)
        gain_writes = []
        class _Monitor:
            Enabled = False

            @property
            def Gain(self):
                return None

            @Gain.setter
            def Gain(self, value):
                gain_writes.append(value)
        monitor = _Monitor()
        api = SimpleNamespace(
            BenchMode=SimpleNamespace(Generator=generator),
            AudibleSignalMonitor=monitor,
        )
        wait_calls = 0

        def wait_then_abort(_screen, _seconds):
            nonlocal wait_calls
            wait_calls += 1
            if wait_calls == 2:  # after the first gain setting, before the next loop iteration
                abort_event.set()

        with patch.object(apx_analyzer, "get_apx_api", return_value=api), \
             patch.object(apx_analyzer, "_wait_audio_test_abortable", side_effect=wait_then_abort):
            with self.assertRaises(TestAbortRequested):
                apx_analyzer.reduce_monitor_gain_to_x1(screen, "x3")
        self.assertEqual(len(gain_writes), 1)
        self.assertTrue(generator.On)  # abort coordinator owns generator shutdown
        screen.register_test_result.assert_not_called()

    def test_monitor_gain_abort_while_waiting_for_operator_stops_without_pass(self):
        abort_event = threading.Event()

        class _AbortWhenOperatorWaits(threading.Event):
            def wait(self, timeout=None):
                abort_event.set()
                return False

        screen = self._screen(abort_event)
        screen.operator_event = _AbortWhenOperatorWaits()
        generator = SimpleNamespace(On=False)
        gain_writes = []
        class _Monitor:
            Enabled = False

            @property
            def Gain(self):
                return None

            @Gain.setter
            def Gain(self, value):
                gain_writes.append(value)
        monitor = _Monitor()
        api = SimpleNamespace(
            BenchMode=SimpleNamespace(Generator=generator),
            AudibleSignalMonitor=monitor,
        )
        with patch.object(apx_analyzer, "get_apx_api", return_value=api), \
             patch.object(apx_analyzer, "_wait_audio_test_abortable", return_value=None):
            with self.assertRaises(TestAbortRequested):
                apx_analyzer.reduce_monitor_gain_to_x1(screen, "x1")
        self.assertEqual(len(gain_writes), 2)  # one loop setting and the existing final x1 setting
        self.assertFalse(monitor.Enabled)
        self.assertFalse(generator.On)  # normal gain adjustment had already shut it down
        screen.register_test_result.assert_not_called()

    def test_abort_during_blocked_monitor_gain_call_retains_owner_and_reports_both_screens(self):
        class _Generator:
            def __init__(self):
                self._on = False
                self.on_writes = []

            @property
            def On(self):
                return self._on

            @On.setter
            def On(self, value):
                self.on_writes.append(bool(value))
                self._on = bool(value)

        class _Monitor:
            def __init__(self):
                self._enabled = False
                self.gain_writes = []
                self.gain_entered = threading.Event()
                self.release_gain = threading.Event()

            @property
            def Enabled(self):
                return self._enabled

            @Enabled.setter
            def Enabled(self, value):
                self._enabled = bool(value)

            @property
            def Gain(self):
                return None

            @Gain.setter
            def Gain(self, value):
                self.gain_writes.append(value)
                self.gain_entered.set()
                if not self.release_gain.wait(5):
                    raise TimeoutError("test did not release fake APx call")

        generator = _Generator()
        monitor = _Monitor()
        handle = SimpleNamespace(
            BenchMode=SimpleNamespace(Generator=generator),
            AudibleSignalMonitor=monitor,
        )
        owner_state = SimpleNamespace(handle=handle, generation=41)

        for screen_module in (single_test_interface, full_test_screen):
            monitor.release_gain.clear()
            monitor.gain_entered.clear()
            monitor.gain_writes.clear()
            generator.on_writes.clear()
            abort_event = threading.Event()
            screen = self._screen(abort_event)
            screen._test_generation = 9
            screen.operator_event = threading.Event()
            screen._active_operation = None
            screen.psu_thread = SimpleNamespace(isRunning=lambda: True)
            screen.init_thread = None
            failures = []

            def run_gain():
                try:
                    apx_analyzer.reduce_monitor_gain_to_x1(screen, "x1")
                except BaseException as exc:
                    failures.append(exc)

            worker = threading.Thread(target=run_gain, name=f"mock-{screen_module.__name__}-apx")
            try:
                with patch.object(apx_analyzer, "get_apx_api", return_value=apx_analyzer._APxOperationProxy()), \
                     patch.object(apx_analyzer.APX_SESSION_OWNER, "snapshot", return_value=owner_state), \
                     patch.object(apx_analyzer.APX_SESSION_OWNER, "update"), \
                     patch.object(apx_analyzer, "apx_session_health",
                                  return_value=("healthy", "mock", handle)), \
                     patch.object(apx_analyzer, "_wait_audio_test_abortable", return_value=None):
                    worker.start()
                    self.assertTrue(monitor.gain_entered.wait(2), "APx gain call did not start")
                    abort_event.set()

                    # Exercise the exact screen-specific abort wait path while
                    # the fake APx COM call is still blocked under APX_IO_LOCK.
                    abort_wait = screen_module.AbortWaitThread(screen)
                    output = StringIO()
                    with patch.object(
                            screen_module, "wait_for_worker",
                            side_effect=TimeoutError(
                                "Timed out after 30000 ms waiting for test worker; hardware cleanup was not started"
                            )), redirect_stdout(output):
                        abort_wait.run()

                    self.assertFalse(apx_analyzer.APX_IO_LOCK.acquire(blocking=False))
                    self.assertEqual(len(monitor.gain_writes), 1)
                    self.assertIn("event=API_CALL_UNRESPONSIVE", output.getvalue())
                    self.assertIn("api_operation='AudibleSignalMonitor.Gain [set]'", output.getvalue())
                    self.assertIn("event=NO_NEW_COMMANDS", output.getvalue())
                    monitor.release_gain.set()
                    worker.join(2)
            finally:
                monitor.release_gain.set()
                worker.join(2)

            self.assertFalse(worker.is_alive())
            self.assertEqual(len(failures), 1)
            self.assertIsInstance(failures[0], TestAbortRequested)
            self.assertEqual(len(monitor.gain_writes), 1)
            self.assertEqual(generator.on_writes, [True])
            self.assertIsNone(apx_analyzer.apx_active_call_snapshot(screen))
            self.assertTrue(apx_analyzer.APX_IO_LOCK.acquire(blocking=False))
            apx_analyzer.APX_IO_LOCK.release()


if __name__ == "__main__":
    unittest.main()
