"""Mocked Equipment Self Test regressions for scope verdict and ISTJ status."""

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import oscilloscope_helper
from devices.device_listeners import STM32Listener
from tests import self_oscilloscope


class OscilloscopeIstjIsolationTests(unittest.TestCase):
    def setUp(self):
        self.screen = SimpleNamespace(
            abort_event=threading.Event(),
            log_signal=SimpleNamespace(emit=Mock()),
            _passed=True,
            device_status={"Microcontroller": True},
        )

    def test_successful_scope_measurement_passes_and_preserves_istj(self):
        with patch.object(oscilloscope_helper, "setup_channels_math_and_measure", return_value=5.0), \
                patch.object(oscilloscope_helper, "_recover_oscilloscope_connection",
                             side_effect=AssertionError("value check must not reconnect")):
            result = oscilloscope_helper.read_osc_meter(self.screen, 4.5, 5.5)

        self.assertEqual(result["result"], "PASS")
        self_oscilloscope._write_osc_result(self.screen, "H19", "I19", result)
        self.assertTrue(self.screen._passed)
        self.assertTrue(self.screen.device_status["Microcontroller"])

    def test_out_of_range_reading_is_fail_without_recovery_or_istj_change(self):
        with patch.object(oscilloscope_helper, "setup_channels_math_and_measure", return_value=6.0), \
                patch.object(oscilloscope_helper, "_recover_oscilloscope_connection",
                             side_effect=AssertionError("value check must not reconnect")):
            result = oscilloscope_helper.read_osc_meter(self.screen, 4.5, 5.5)

        self.assertEqual(result["result"], "FAIL")
        self_oscilloscope._write_osc_result(self.screen, "H19", "I19", result)
        self.assertFalse(self.screen._passed)
        self.assertTrue(self.screen.device_status["Microcontroller"])

    def test_scope_transport_failure_uses_osc_recovery_path(self):
        class Instrument:
            def __init__(self, answers):
                self.answers = iter(answers)

            def query(self, _command):
                answer = next(self.answers)
                if isinstance(answer, Exception):
                    raise answer
                return answer

        class Connection:
            def __init__(self, instrument):
                self.instrument = instrument

            def is_connected(self):
                return self.instrument is not None

        old = Connection(Instrument([OSError("VI_ERROR_IO")]))
        recovered = Connection(Instrument(["TEKTRONIX,TBS,123,1.0"]))
        self.screen.osc_conn = old

        def recover(screen):
            screen.osc_conn = recovered
            return True

        with patch.object(oscilloscope_helper, "_recover_oscilloscope_connection",
                          side_effect=recover) as recovery:
            response = oscilloscope_helper.osc_query_with_recovery(self.screen, "*IDN?")

        self.assertEqual(response, "TEKTRONIX,TBS,123,1.0")
        recovery.assert_called_once_with(self.screen)
        self.assertTrue(self.screen.device_status["Microcontroller"])

    def test_actual_missing_istj_com_port_emits_disconnect(self):
        ser = SimpleNamespace(
            isOpen=lambda: True,
            is_open=True,
            port="COM_MISSING",
            close=Mock(),
        )
        listener = STM32Listener(ser)
        events = []
        listener.disconnected.connect(lambda device, message: events.append((device, message)))

        import serial.tools.list_ports
        with patch.object(serial.tools.list_ports, "comports", return_value=[]), \
                patch.object(STM32Listener, "msleep", return_value=None):
            listener.run()

        self.assertEqual(len(events), 1)
        self.assertIn("COM port vanished", events[0][1])


if __name__ == "__main__":
    unittest.main()
