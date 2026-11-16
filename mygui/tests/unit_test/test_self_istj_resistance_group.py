"""Mocked regression coverage for the J50 resistance measurement sequence."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core.test_abort import TestAbortRequested as _TestAbortRequested
from tests import self_istj


class J50ResistanceTest(unittest.TestCase):
    def _run(self, j50_result=None):
        events = []
        writes = []
        dmm_calls = []
        results = []
        screen = SimpleNamespace(
            check_abort=MagicMock(),
            log_signal=SimpleNamespace(emit=MagicMock()),
            register_test_result=results.append,
        )

        def send_relay(command):
            events.append(command.__name__)
            return True

        def read_resistance(_screen, label, minimum, maximum):
            dmm_calls.append((label, minimum, maximum))
            if label == "J50 Resistance" and j50_result is not None:
                return j50_result
            return {"observation": "1000", "result": "PASS"}

        with patch.object(self_istj.STM32RelayController,
                          "send_with_retry_self_test", side_effect=send_relay), \
             patch.object(self_istj, "_dmm_module") as dmm, \
             patch.object(self_istj, "write_self_test_excel",
                          side_effect=lambda cell, value: writes.append((cell, value))), \
             patch.object(self_istj.time, "sleep"):
            dmm.read_resistance_for_self_test.side_effect = read_resistance
            passed = self_istj._run_resistance_test(screen)

        return passed, events, writes, dmm.read_resistance_for_self_test.call_args_list, results, screen

    def _run_istj_abort(self, abort_stage):
        events = []
        abort_markers = {
            "immediately_after_j50_on": "ABORT AFTER J50 ON",
            "during_j50_measurement": "ABORT DURING J50 MEASUREMENT",
            "after_j50_before_j49": "ABORT AFTER J50 OFF BEFORE J49 ON",
            "during_later_group3_measurement": "ABORT DURING J49 MEASUREMENT",
        }
        marker = abort_markers[abort_stage]
        screen = SimpleNamespace(log_signal=SimpleNamespace(emit=MagicMock()))
        screen.confirm_board_connected = MagicMock()
        screen.abortable_sleep = MagicMock()

        def check_abort():
            if (abort_stage == "after_j50_before_j49"
                    and "set_j50_off" in events and "set_j49_on" not in events
                    and marker not in events):
                events.append(marker)
                raise _TestAbortRequested("mock abort between J50 and J49")

        screen.check_abort = check_abort

        def send_relay(command):
            events.append(command.__name__)
            if abort_stage == "immediately_after_j50_on" and command.__name__ == "set_j50_on":
                events.append(marker)
                raise _TestAbortRequested("mock abort after J50 ON")
            return True

        def read_resistance(_screen, label, _minimum, _maximum):
            events.append(f"MEASURE {label}")
            if abort_stage == "during_j50_measurement" and label == "J50 Resistance":
                events.append(marker)
                raise _TestAbortRequested("mock abort during J50 DMM read")
            if abort_stage == "during_later_group3_measurement" and label == "J49 Resistance":
                events.append(marker)
                raise _TestAbortRequested("mock abort during later Group 3 DMM read")
            return {"observation": "1000", "result": "PASS"}

        with patch.object(self_istj, "set_ch1_ch2_scale_10v"), \
             patch.object(self_istj, "set_popup_title"), \
             patch.object(self_istj, "write_self_test_excel"), \
             patch.object(self_istj.time, "sleep"), \
             patch.object(self_istj, "_psu_ch1_off"), \
             patch.object(self_istj, "_psu_ch2_off"), \
             patch.object(self_istj.STM32RelayController,
                          "send_with_retry_self_test", side_effect=send_relay), \
             patch.object(self_istj._dmm_module,
                          "read_resistance_for_self_test", side_effect=read_resistance), \
             patch("devices.apx_analyzer.generator_control"):
            with self.assertRaises(_TestAbortRequested):
                self_istj.run(screen)

        return events, marker

    def test_abort_tail_explicitly_turns_j50_off_and_preserves_other_relay_commands(self):
        events = []
        screen = SimpleNamespace(log_signal=SimpleNamespace(emit=MagicMock()))
        with patch.object(self_istj, "_psu_ch1_off"), \
             patch.object(self_istj, "_psu_ch2_off"), \
             patch("devices.apx_analyzer.generator_control"), \
             patch.object(self_istj.STM32RelayController,
                          "send_with_retry_self_test",
                          side_effect=lambda command: events.append(command.__name__) or True):
            self_istj._istj_shutdown_tail(screen)

        self.assertEqual(events, [
            "set_s21_off", "set_s22_off", "set_s26_off", "set_s23_local",
            "set_s24_off", "set_s25_off", "set_s27_off", "set_s29_off",
            "set_s30_off", "set_s32_off", "set_s34_off", "set_s33_off",
            "set_s35_off", "set_j50_off",
        ])
        self.assertEqual(events[-1], "set_j50_off", "J50 must be switched OFF before abort cleanup returns")

    def test_abort_at_each_group3_stage_runs_j50_off_cleanup(self):
        for stage in (
            "immediately_after_j50_on",
            "during_j50_measurement",
            "after_j50_before_j49",
            "during_later_group3_measurement",
        ):
            with self.subTest(stage=stage):
                events, marker = self._run_istj_abort(stage)
                abort_index = events.index(marker)
                self.assertIn("set_j50_on", events[:abort_index + 1])
                self.assertIn("set_j50_off", events[abort_index + 1:])
                if stage == "during_j50_measurement":
                    self.assertIn("MEASURE J50 Resistance", events[:abort_index + 1])
                if stage == "after_j50_before_j49":
                    self.assertLess(events.index("set_j50_off"), abort_index)
                    self.assertNotIn("set_j49_on", events)
                if stage == "during_later_group3_measurement":
                    self.assertIn("MEASURE J49 Resistance", events[:abort_index + 1])

    def test_j50_is_measured_written_to_row_93_and_switched_off_before_j49(self):
        passed, events, writes, dmm_calls, results, screen = self._run()

        self.assertTrue(passed)
        self.assertEqual(results, ["PASS"])
        self.assertLess(events.index("set_j50_on"), events.index("set_j50_off"))
        self.assertLess(events.index("set_j50_off"), events.index("set_j49_on"))
        self.assertIn(("J50 Resistance", "882", "12000"),
                      [(call.args[1], call.args[2], call.args[3]) for call in dmm_calls])
        self.assertIn(("F93", "CONNECTED"), writes)
        self.assertIn(("G93", "882.00 Ω - 12.00 kΩ"), writes)
        self.assertIn(("H93", "1.00 kΩ"), writes)
        self.assertIn(("I93", "PASS"), writes)

    def test_j50_resistance_failure_marks_row_and_fails_overall_test(self):
        passed, _events, writes, _dmm_calls, results, _screen = self._run(
            {"observation": "15000", "result": "FAIL"},
        )

        self.assertFalse(passed)
        self.assertEqual(results, ["FAIL"])
        self.assertIn(("H93", "15.00 kΩ"), writes)
        self.assertIn(("I93", "FAIL"), writes)


if __name__ == "__main__":
    unittest.main()
