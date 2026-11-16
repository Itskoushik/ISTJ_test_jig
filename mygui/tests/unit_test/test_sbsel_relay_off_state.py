import io
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests import self_istj
from core.stm32_commands import STM32RelayController


def _command(name):
    def command():
        return True
    command.__name__ = name
    return command


class SBSELRelayOffStateTests(unittest.TestCase):
    def setUp(self):
        self.pairs = [
            ("S15/J13", _command("set_s15_on"), _command("set_s15_off"),
             _command("set_j13_on"), _command("set_j13_off"), 146),
            ("S16/J14", _command("set_s16_on"), _command("set_s16_off"),
             _command("set_j14_on"), _command("set_j14_off"), 148),
            ("S17/J15", _command("set_s17_on"), _command("set_s17_off"),
             _command("set_j15_on"), _command("set_j15_off"), 150),
            ("S18/J16", _command("set_s18_on"), _command("set_s18_off"),
             _command("set_j16_on"), _command("set_j16_off"), 152),
        ]
        self.screen = SimpleNamespace(
            log_signal=SimpleNamespace(emit=Mock()),
            check_abort=Mock(),
        )

    def _run(self, send_side_effect=None):
        commands = []
        terminal = io.StringIO()

        def send(command):
            commands.append(command.__name__)
            if send_side_effect is not None:
                return send_side_effect(command)
            return True

        currents = iter([0.10, 0.12] + [value for _ in self.pairs
                                          for value in (0.12, 0.14, 0.14, 0.16)])
        with redirect_stdout(terminal), \
             patch.object(self_istj, "_SBSEL_PAIRS", self.pairs), \
             patch.object(self_istj, "_read_ch3_current", side_effect=lambda *_: next(currents)), \
             patch.object(self_istj, "read_apx_thd_freq", return_value={
                 "frequency": 1000.0, "thdn": 0.1, "result": "PASS",
             }), \
             patch.object(self_istj, "write_self_test_excel"), \
             patch.object(self_istj.time, "sleep"), \
             patch.object(STM32RelayController, "send_with_retry_self_test", side_effect=send):
            passed = self_istj._run_sbsel_test(self.screen)
        return passed, commands, terminal.getvalue()

    def test_failed_s16_off_fails_sbsel_and_stops_later_pair_measurements(self):
        passed, commands, terminal = self._run(
            lambda command: command.__name__ != "set_s16_off"
        )
        self.assertFalse(passed)
        self.assertIn("set_s16_off", commands)
        self.assertNotIn("set_s17_on", commands)
        self.assertEqual(commands[-1], "set_s35_off")
        self.assertIn("[SB SEL] S16 OFF command failed", terminal)
        self.assertNotIn(
            "[SB SEL] S16 OFF command acknowledged "
            "(relay state not independently verified)", terminal,
        )
        gui_log = "\n".join(
            str(entry.args[0]) for entry in self.screen.log_signal.emit.call_args_list
        )
        self.assertNotIn("[SB SEL] Switching", gui_log)
        self.assertNotIn("[SB SEL] S16 OFF command", gui_log)


if __name__ == "__main__":
    unittest.main()
