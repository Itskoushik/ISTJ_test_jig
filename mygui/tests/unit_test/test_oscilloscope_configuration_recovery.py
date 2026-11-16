"""Mocked regressions for Equipment Self Test scope setup and RMS reads."""

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import oscilloscope_helper


class _Scope:
    def __init__(self, *, values=None, fail_first_write=False, wrong_math=False):
        self.values = list(values or ["5.0"])
        self.fail_first_write = fail_first_write
        self.wrong_math = wrong_math
        self.writes = []
        self.queries = []
        self.closed = False

    def write(self, command):
        self.writes.append(command)
        if self.fail_first_write:
            self.fail_first_write = False
            raise TimeoutError("mock VISA write timeout")

    def query(self, command):
        self.queries.append(command)
        if command.endswith(":VALue?"):
            return self.values.pop(0) if self.values else ""
        if command == "MATH:DEFINE?":
            return '"CH1+CH2"' if self.wrong_math else '"CH1-CH2"'
        if command == "MATH:LABel?":
            return '"RES"'
        if command == "SELect:MATH?":
            return ":SELECT:MATH 1"
        if command.startswith("SELect:CH"):
            return ":SELECT:CH1 1" if command.endswith("CH1?") else ":SELECT:CH2 1"
        if command.endswith(":SOUrce1?"):
            return "MATH" if ":MEAS5:" in command or ":MEAS6:" in command else (
                "CH1" if ":MEAS1:" in command or ":MEAS2:" in command else "CH2"
            )
        if command.endswith(":TYPe?"):
            return "FREQUENCY" if any(f":MEAS{i}:" in command for i in (1, 3, 5)) else "RMS"
        if command.endswith(":STATE?"):
            return "1"
        raise AssertionError(f"Unexpected scope query: {command}")

    def close(self):
        self.closed = True


class _Connection:
    def __init__(self, instrument):
        self.instrument = instrument
        self.resource_string = "USB::MOCK::SCOPE"

    def is_connected(self):
        return self.instrument is not None


class OscilloscopeConfigurationRecoveryTests(unittest.TestCase):
    def screen(self, scope):
        return SimpleNamespace(
            osc_conn=_Connection(scope),
            abort_event=threading.Event(),
            log_signal=SimpleNamespace(emit=Mock()),
        )

    def test_configuration_readback_and_rms_succeed(self):
        instrument = _Scope(values=["5.0"])
        screen = self.screen(instrument)
        with patch.object(oscilloscope_helper.time, "sleep"):
            result = oscilloscope_helper.setup_channels_math_and_measure(screen)
        self.assertEqual(result, 5.0)
        self.assertIn("MATH:DEFINE?", instrument.queries)
        self.assertIn("MEASUrement:MEAS6:STATE?", instrument.queries)

    def test_ambiguous_configuration_write_replays_idempotent_setup_once_after_recovery(self):
        stale = _Scope(fail_first_write=True)
        replacement = _Scope(values=["5.0"])
        screen = self.screen(stale)

        def recover(target):
            target.osc_conn = _Connection(replacement)
            return True

        with patch.object(oscilloscope_helper, "_recover_oscilloscope_connection",
                          side_effect=recover), patch.object(oscilloscope_helper.time, "sleep"):
            self.assertEqual(oscilloscope_helper.setup_channels_math_and_measure(screen), 5.0)

        self.assertEqual(stale.writes, ["SELect:CH1 ON"])
        self.assertEqual(replacement.writes[0], "SELect:CH1 ON")
        self.assertEqual(replacement.writes.count("MEASUrement:MEAS6:STATE ON"), 1)

    def test_configuration_mismatch_is_not_accepted_as_success(self):
        instrument = _Scope(values=["5.0"], wrong_math=True)
        screen = self.screen(instrument)
        with patch.object(oscilloscope_helper.time, "sleep"):
            self.assertIsNone(oscilloscope_helper.setup_channels_math_and_measure(screen))
        self.assertEqual(instrument.writes.count("SELect:CH1 ON"), 2)

    def test_first_empty_rms_read_is_retried_within_bounded_window(self):
        instrument = _Scope(values=["", "5.0"])
        screen = self.screen(instrument)
        with patch.object(oscilloscope_helper.time, "sleep") as delay:
            self.assertEqual(oscilloscope_helper.setup_channels_math_and_measure(screen), 5.0)
        value_queries = [q for q in instrument.queries if q.endswith(":VALue?")]
        self.assertEqual(len(value_queries), 2)
        delay.assert_any_call(1.0 / 3.0)

    def test_permanent_malformed_rms_returns_none(self):
        instrument = _Scope(values=["bad", "", "bad"])
        screen = self.screen(instrument)
        with patch.object(oscilloscope_helper.time, "sleep"):
            self.assertIsNone(oscilloscope_helper.setup_channels_math_and_measure(screen))
        self.assertEqual(
            len([q for q in instrument.queries if q.endswith(":VALue?")]), 3
        )


if __name__ == "__main__":
    unittest.main()
