"""Mock-only regression coverage for DMM resistance result validation."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core import dmm_reader


class DmmResistanceFiniteValidationTests(unittest.TestCase):
    def setUp(self):
        self.results = []
        self.screen = SimpleNamespace(
            log_signal=SimpleNamespace(emit=MagicMock()),
            register_test_result=self.results.append,
        )

    def _read(self, raw, minimum=100, maximum=200):
        with patch.object(dmm_reader, "execute_dmm_operation", return_value=raw):
            return dmm_reader.read_resistance(
                self.screen, "Resistance", min_val=minimum, max_val=maximum,
            )

    def test_finite_readings_keep_below_in_range_and_above_results(self):
        self.assertEqual(self._read("99")['result'], "FAIL")
        self.assertEqual(self._read("150")['result'], "PASS")
        self.assertEqual(self._read("201")['result'], "FAIL")
        self.assertEqual(self.results, ["FAIL", "PASS", "FAIL"])

    def test_nonfinite_and_malformed_readings_are_failures(self):
        for response in ("NaN", "nan", "inf", "-inf", "Infinity", "", "not a number", "12 furlongs"):
            with self.subTest(response=response):
                self.results.clear()
                result = self._read(response)
                self.assertEqual(result['result'], "FAIL")
                self.assertEqual(self.results, ["FAIL"])

    def test_nonfinite_limit_is_rejected_instead_of_disabling_range_check(self):
        with patch.object(dmm_reader, "execute_dmm_operation", return_value="150"):
            result = dmm_reader.read_resistance(
                self.screen, "Resistance", min_val="NaN", max_val="200",
            )
        self.assertEqual(result['result'], "FAIL")
        self.assertEqual(self.results, ["FAIL"])

    def test_communication_error_is_a_reported_failure(self):
        with patch.object(dmm_reader, "execute_dmm_operation", side_effect=OSError("VISA timeout")):
            result = dmm_reader.read_resistance(self.screen, "Resistance", 100, 200)
        self.assertEqual(result['result'], "FAIL")
        self.assertEqual(self.results, ["FAIL"])

    def test_self_test_reader_already_rejects_nonfinite_values_and_registers_failure(self):
        with patch.object(dmm_reader, "execute_dmm_operation_for_self_test", return_value="NaN"):
            result = dmm_reader.read_resistance_for_self_test(self.screen, "Resistance", 100, 200)
        self.assertEqual(result['result'], "FAIL")
        self.assertEqual(self.results, ["FAIL"])


if __name__ == "__main__":
    unittest.main()
