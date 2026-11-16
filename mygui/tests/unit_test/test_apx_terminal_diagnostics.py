"""APx internal diagnostics remain on stdout and out of Running Logs."""

import re
import threading
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QApplication
from devices import apx_analyzer
from screens import full_test_screen


class ApxTerminalDiagnosticsTests(unittest.TestCase):
    def test_relay_reset_diagnostics_are_terminal_only(self):
        screen = SimpleNamespace(log_signal=SimpleNamespace(emit=MagicMock()))
        live = object()
        output = StringIO()
        with patch.object(apx_analyzer, "get_apx", return_value=live), \
             patch.object(apx_analyzer, "generator_control", return_value=False), \
             patch.object(apx_analyzer, "read_generator_state", return_value=False), \
             patch.object(apx_analyzer, "close_apx") as close_apx, \
             redirect_stdout(output):
            self.assertTrue(apx_analyzer.ensure_apx_generator_off_for_relay_reset(screen))

        terminal = output.getvalue()
        self.assertIn("APx Generator OFF verified", terminal)
        self.assertIn("command_return=False, readback=False", terminal)
        self.assertEqual(sum("APx Generator OFF verified" in line for line in terminal.splitlines()), 1)
        self.assertRegex(terminal, r"\[\d{2}:\d{2}:\d{2}\]")
        screen.log_signal.emit.assert_not_called()
        close_apx.assert_not_called()

    def test_generator_off_command_does_not_read_back_state(self):
        generator = SimpleNamespace(AutoOn=True, On=True)
        apx = SimpleNamespace(
            Version=SimpleNamespace(SoftwareVersion="test"), IsDemoMode=False,
            BenchMode=SimpleNamespace(Generator=generator),
        )
        screen = SimpleNamespace(log_signal=SimpleNamespace(emit=MagicMock()))
        output = StringIO()
        with patch.object(apx_analyzer, "apx", apx), redirect_stdout(output):
            result = apx_analyzer.generator_control(screen, state="off")

        self.assertTrue(result)
        self.assertIn("[APX] Generator OFF command sent; state not queried.", output.getvalue())
        self.assertFalse(generator.On)
        screen.log_signal.emit.assert_not_called()

    def test_generator_frequency_and_amplitude_status_go_to_both_destinations(self):
        for frequency, level, expected_value in (
            (200, "750.0 uVrms", "0.00075 Vrms"),
            (1000, "1.0 mVrms", "0.001 Vrms"),
        ):
            with self.subTest(frequency=frequency, level=level):
                generator = SimpleNamespace(
                    AutoOn=True, On=False,
                    Frequency=SimpleNamespace(Value=None),
                    Levels=SimpleNamespace(SetValue=MagicMock()),
                )
                session = SimpleNamespace(
                    Version=SimpleNamespace(SoftwareVersion="test"), IsDemoMode=False,
                    BenchMode=SimpleNamespace(Generator=generator),
                )
                screen = SimpleNamespace(log_signal=SimpleNamespace(emit=MagicMock()))
                expected = f"[APX] Generator frequency set to {frequency} Hz at {level}"
                output = StringIO()
                with patch.object(apx_analyzer, "apx", session), \
                     patch.object(apx_analyzer, "_generator_scale_factor", 1.0), \
                     redirect_stdout(output):
                    apx_analyzer.generator_control(screen, level=level, frequency=frequency)

                terminal_lines = [line for line in output.getvalue().splitlines()
                                  if expected in line]
                self.assertEqual(len(terminal_lines), 1)
                self.assertRegex(terminal_lines[0], r"^\[\d{2}:\d{2}:\d{2}\] " + re.escape(expected) + r"$")
                screen.log_signal.emit.assert_called_once_with(expected, False)
                self.assertEqual(generator.Frequency.Value, frequency)
                generator.Levels.SetValue.assert_called_once_with(
                    apx_analyzer.OutputChannelIndex.Ch1, expected_value,
                )

    def test_followup_configuration_reuses_session_after_intermediate_generator_off(self):
        original_apx = apx_analyzer.apx
        session = MagicMock()
        # The central guard requires a healthy, non-demo application session.
        session.Version.SoftwareVersion = "test"
        session.IsDemoMode = False
        screen = SimpleNamespace(
            is_junction_box_mode=lambda: True,
            log_signal=SimpleNamespace(emit=MagicMock()),
        )
        try:
            apx_analyzer.apx = session
            with patch.object(apx_analyzer, "generator_control", return_value=False), \
                 patch.object(apx_analyzer, "read_generator_state", return_value=False), \
                 patch.object(apx_analyzer, "connect_apx") as connect, \
                 patch.object(apx_analyzer, "close_apx") as close:
                self.assertTrue(apx_analyzer.ensure_apx_generator_off_for_relay_reset(screen))
                self.assertTrue(apx_analyzer.configure_apx_jb(screen))
            connect.assert_not_called()
            close.assert_not_called()
            self.assertIs(apx_analyzer.get_apx(), session)
        finally:
            apx_analyzer.apx = original_apx

    def test_full_test_rich_popup_signal_uses_bound_qt_slot(self):
        source = Path(full_test_screen.__file__).read_text(encoding="utf-8")
        self.assertIn(
            "self.show_popup_signal[str, str, object, str, object, bool, int].connect(\n"
            "            self.show_operator_popup_rich_sized",
            source,
        )
        self.assertNotIn("lambda a, b, c, d, e, f, g:", source)

    def test_junction_box_initialization_diagnostics_capture_worker_identity(self):
        completed = threading.Event()
        worker_threads = []
        screen = SimpleNamespace(
            run_initialization=lambda: (worker_threads.append(threading.get_ident()), completed.set()),
        )
        worker = full_test_screen.InitializationThread(screen)
        output = StringIO()
        with redirect_stdout(output):
            worker.start()
            self.assertTrue(completed.wait(2))
            worker.wait()

        self.assertEqual(len(worker_threads), 1)
        self.assertNotEqual(worker_threads[0], threading.get_ident())
        self.assertIn("Initialization worker started", output.getvalue())
        self.assertIn("Initialization worker finished", output.getvalue())

    def test_slow_initialization_worker_does_not_block_gui_event_processing(self):
        app = QApplication.instance() or QApplication([])
        entered = threading.Event()
        release = threading.Event()
        ready = threading.Event()
        screen = SimpleNamespace(
            _prepare_startup_hardware=lambda: (entered.set(), release.wait(2), (True, ""))[2],
        )
        worker = full_test_screen.StartupPreparationThread(screen)
        worker.prepared.connect(lambda *_: ready.set())
        worker.start()
        self.assertTrue(entered.wait(2))

        callback_ran = []
        QTimer.singleShot(0, lambda: callback_ran.append(True))
        app.processEvents()
        self.assertEqual(callback_ran, [True])
        self.assertFalse(ready.is_set(), "the mocked hardware operation should still be blocked")

        release.set()
        self.assertTrue(worker.wait(2000))
        app.processEvents()
        self.assertTrue(ready.is_set())


if __name__ == "__main__":
    unittest.main()
