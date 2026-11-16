"""Regression coverage for explicit, lock-safe Single Test CH2 shutdown."""

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from screens import full_test_screen, single_test_interface


class SingleTestChannel2OffTests(unittest.TestCase):
    @staticmethod
    def _attach_command_adapter(screen, screen_type):
        def command(scpi):
            return screen._psu_transaction(
                lambda inst: str(inst.query(scpi)).strip()
                if "?" in scpi else (inst.write(scpi) or "")
            )
        screen.psu_send_command = command
        screen._ensure_psu_channel_off = screen_type._ensure_psu_channel_off.__get__(screen)

    def test_single_test_targets_ch2_with_explicit_command(self):
        instrument = MagicMock()
        instrument.query.side_effect = ["ON", "ON", "0"]
        lock = threading.RLock()
        owner = SimpleNamespace(psu_inst=instrument, psu_lock=lock)
        screen = SimpleNamespace(
            psu_owner=owner, psu_inst=instrument, psu_lock=lock,
        )
        screen._psu_transaction = single_test_interface.SingleTestScreen._psu_transaction.__get__(screen)
        self._attach_command_adapter(screen, single_test_interface.SingleTestScreen)

        with patch.object(single_test_interface.time, "sleep"):
            single_test_interface.SingleTestScreen.channel_2_off(screen)

        instrument.write.assert_called_once_with(":OUTP CH2,OFF")
        self.assertNotIn(
            unittest.mock.call("OUTP OFF"), instrument.write.call_args_list,
        )

    def test_concurrent_ch3_selection_cannot_redirect_single_test_ch2_off(self):
        lock = threading.RLock()
        command_entered = threading.Event()
        release_command = threading.Event()
        selector_attempted = threading.Event()
        selector_acquired = threading.Event()
        events = []
        outputs = {2: True, 3: True}

        class Instrument:
            def __init__(self):
                self.off_verified = False

            def query(self, command):
                if command.lstrip(":") == "OUTP? CH2":
                    return "0" if self.off_verified else "1"
                return ""

            def write(self, command):
                with lock:
                    command = command.lstrip(":")
                    events.append(command)
                    if command == "OUTP CH2,OFF":
                        command_entered.set()
                        if not release_command.wait(2):
                            raise TimeoutError("test did not release the CH2 command")
                        outputs[2] = False
                        self.off_verified = True
                    elif command == "INST:NSEL 3":
                        events.append("SELECTED CH3")

        instrument = Instrument()
        owner = SimpleNamespace(psu_inst=instrument, psu_lock=lock)
        screen = SimpleNamespace(
            psu_owner=owner, psu_inst=instrument, psu_lock=lock,
        )
        screen._psu_transaction = single_test_interface.SingleTestScreen._psu_transaction.__get__(screen)
        self._attach_command_adapter(screen, single_test_interface.SingleTestScreen)

        off_worker = threading.Thread(
            target=single_test_interface.SingleTestScreen.channel_2_off,
            args=(screen,),
        )

        def select_ch3():
            selector_attempted.set()
            with lock:
                instrument.write("INST:NSEL 3")
                selector_acquired.set()

        selector = threading.Thread(target=select_ch3)
        with patch.object(single_test_interface.time, "sleep"):
            off_worker.start()
            self.assertTrue(command_entered.wait(1), "CH2 transaction did not start")
            selector.start()
            self.assertTrue(selector_attempted.wait(1))
            self.assertFalse(
                selector_acquired.wait(0.05),
                "another PSU operation entered while CH2 OFF held the shared lock",
            )
            release_command.set()
            off_worker.join(2)
            selector.join(2)

        self.assertFalse(off_worker.is_alive())
        self.assertFalse(selector.is_alive())
        self.assertTrue(selector_acquired.is_set())
        self.assertEqual(events, ["OUTP CH2,OFF", "INST:NSEL 3", "SELECTED CH3"])
        self.assertFalse(outputs[2], "CH2 should be turned off")
        self.assertTrue(outputs[3], "CH3 must remain on")

    def test_full_test_keeps_explicit_ch2_shutdown(self):
        instrument = MagicMock()
        instrument.query.side_effect = ["ON", "ON", "0"]
        events = []
        instrument.write.side_effect = lambda command: events.append(command)
        lock = threading.RLock()
        owner = SimpleNamespace(psu_inst=instrument, psu_lock=lock)
        screen = SimpleNamespace(
            psu_owner=owner, psu_inst=instrument, psu_lock=lock,
        )
        screen._psu_transaction = full_test_screen.FullTestScreen._psu_transaction.__get__(screen)
        self._attach_command_adapter(screen, full_test_screen.FullTestScreen)

        with patch.object(full_test_screen.time, "sleep"):
            full_test_screen.FullTestScreen.channel_2_off(screen)

        self.assertIn(":OUTP CH2,OFF", events)
        self.assertNotIn("OUTP OFF", events)


if __name__ == "__main__":
    unittest.main()
