"""Relay default-state sweep must not report interrupted cleanup as success."""

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core.stm32_commands import STM32RelayController


class RelayAbortSweepTests(unittest.TestCase):
    def setUp(self):
        # The application keeps one process-wide registry. These tests replace
        # the relay controller's legacy cache directly, so isolate them from a
        # registry published by any earlier test.
        self._session_registry = STM32RelayController._session_registry
        STM32RelayController.register_session_registry(None)

    def tearDown(self):
        STM32RelayController.register_session_registry(self._session_registry)

    def test_pre_set_abort_event_interrupts_sweep_and_returns_failure(self):
        abort_event = threading.Event()
        abort_event.set()
        screen = SimpleNamespace(abort_event=abort_event)
        ser = MagicMock(is_open=True, port="COM_MOCK")
        progress = []

        with patch.object(STM32RelayController, "_cached_port", "COM_MOCK"), \
                patch.object(STM32RelayController, "_default_state_conn", ser), \
                patch.object(STM32RelayController, "_active_screen", screen), \
                patch.object(STM32RelayController, "_emit_default_progress",
                             side_effect=lambda event, *args: progress.append((event, args))), \
                patch("core.stm32_commands.time.sleep"):
            result = STM32RelayController.set_default_states()

        self.assertFalse(result)
        self.assertEqual(progress[0][0], "start")
        self.assertEqual(progress[-1][0], "abort")
        self.assertFalse(any(event == "end" for event, _args in progress))
        ser.write.assert_not_called()

    def test_cleanup_window_allows_complete_sweep_and_completion_notification(self):
        abort_event = threading.Event()
        abort_event.set()
        screen = SimpleNamespace(abort_event=abort_event)
        ser = MagicMock(is_open=True, port="COM_MOCK")
        progress = []

        with patch.object(STM32RelayController, "_cached_port", "COM_MOCK"), \
                patch.object(STM32RelayController, "_default_state_conn", ser), \
                patch.object(STM32RelayController, "_active_screen", screen), \
                patch.object(STM32RelayController, "_send_on_open_conn", return_value=True), \
                patch.object(STM32RelayController, "_emit_default_progress",
                             side_effect=lambda event, *args: progress.append((event, args))), \
                patch("core.stm32_commands.time.sleep"):
            abort_event.clear()
            try:
                result = STM32RelayController.set_default_states()
            finally:
                abort_event.set()

        self.assertTrue(result)
        self.assertTrue(abort_event.is_set())
        self.assertEqual(progress[0][0], "start")
        self.assertEqual(progress[-1][0], "end")
        self.assertTrue(any(event == "relay_done" for event, _args in progress))


if __name__ == "__main__":
    unittest.main()
