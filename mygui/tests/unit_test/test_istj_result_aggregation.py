"""Hardware-free checks for ISTJ section-to-run result propagation."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tests import self_istj


class _Signal:
    def __init__(self):
        self.items = []

    def emit(self, *args):
        self.items.append(args)


class IstjResultAggregationTests(unittest.TestCase):
    def setUp(self):
        self.screen = SimpleNamespace(
            log_signal=_Signal(),
            _passed=True,
            check_abort=lambda: None,
            confirm_board_connected=lambda: None,
            abortable_sleep=lambda _seconds: None,
        )

    def _run_sequence_with_results(self, results):
        with patch.object(self_istj, "_run_resistance_test", return_value=results[0]), \
                patch.object(self_istj, "_run_pairing_test", return_value=results[1]), \
                patch.object(self_istj, "_run_visual_inspection_test", return_value=results[2]), \
                patch.object(self_istj, "_run_norm_stby_remote_test", return_value=results[3]), \
                patch.object(self_istj, "_run_voltage_relay_test", return_value=results[4]), \
                patch.object(self_istj, "_psu_ch1_off"), \
                patch.object(self_istj, "_psu_ch2_off"):
            return self_istj._run_istj_sequence(self.screen)

    def test_failed_required_section_marks_istj_failed_and_suppresses_success(self):
        result = self._run_sequence_with_results([True, True, True, True, False])
        messages = [item[0] for item in self.screen.log_signal.items]

        self.assertFalse(result)
        self.assertFalse(self.screen._passed)
        self.assertIn("ISTJ SELF TEST COMPLETED WITH FAILURES", messages[-1])
        self.assertFalse(any("SUCCESSFULLY COMPLETED ISTJ SELF TEST" in m for m in messages))

    def test_all_required_sections_passing_emits_success(self):
        result = self._run_sequence_with_results([True] * 5)
        messages = [item[0] for item in self.screen.log_signal.items]

        self.assertTrue(result)
        self.assertTrue(self.screen._passed)
        self.assertTrue(any("SUCCESSFULLY COMPLETED ISTJ SELF TEST" in m for m in messages))


if __name__ == "__main__":
    unittest.main()
