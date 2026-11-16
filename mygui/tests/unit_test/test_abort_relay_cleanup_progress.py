"""Mock-only tests for abort cleanup progress reaching its actual Qt widgets."""

import os
import threading
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from core.self_test_relay_manager import AbortRelayCleanupDialog


class AbortRelayCleanupProgressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _run_cleanup_dialog(self, outcomes):
        relays = [(f"R{i + 1}", f"relay_{i + 1}") for i in range(len(outcomes))]
        result_by_attr = {attr: result for (_, attr), result in zip(relays, outcomes)}
        dialog = AbortRelayCleanupDialog(
            relays, send=lambda attr: result_by_attr[attr]
        )
        dialog._worker.start()
        self.assertTrue(dialog._worker.wait(3000))
        self.app.processEvents()
        return dialog

    def test_verified_relay_updates_reach_progress_bar_and_complete_at_100(self):
        dialog = self._run_cleanup_dialog([True, True, True])

        self.assertEqual(dialog.bar.value(), 3)
        self.assertEqual(dialog.bar.maximum(), 3)
        self.assertEqual(dialog.pct_lbl.text(), "100%")
        self.assertEqual(dialog.failed, [])
        self.assertTrue(dialog.finish_btn.isEnabled())
        self.assertEqual(dialog.thread(), self.app.thread())

    def test_failed_relay_remains_incomplete_and_does_not_show_100_percent(self):
        dialog = self._run_cleanup_dialog([True, False, True])

        self.assertEqual(dialog.bar.value(), 3)
        self.assertEqual(dialog.bar.maximum(), 3)
        self.assertEqual(dialog.pct_lbl.text(), "100% (incomplete)")
        self.assertEqual(dialog.failed, ["R2"])
        self.assertIn("2 of 3", dialog.status_lbl.text())
        self.assertEqual(dialog.badge._state, "fail")
        self.assertTrue(dialog.finish_btn.isEnabled())

    def test_progress_updates_while_next_relay_is_still_running(self):
        second_started = threading.Event()
        release_second = threading.Event()

        def slow_send(attr):
            if attr == "relay_2":
                second_started.set()
                self.assertTrue(release_second.wait(2))
            return True

        relays = [(f"R{i}", f"relay_{i}") for i in range(1, 4)]
        dialog = AbortRelayCleanupDialog(relays, send=slow_send)
        dialog._worker.start()
        try:
            self.assertTrue(second_started.wait(2))
            deadline = time.monotonic() + 2
            while dialog.bar.value() < 1 and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.005)
            self.assertEqual(dialog.bar.value(), 1)
            self.assertTrue(dialog._worker.isRunning())
            self.assertIn("1/3", dialog.status_lbl.text())
        finally:
            release_second.set()
        self.assertTrue(dialog._worker.wait(3000))
        self.app.processEvents()
        self.assertEqual(dialog.bar.value(), 3)

    def test_duplicate_progress_delivery_does_not_double_count_confirmed_relays(self):
        dialog = AbortRelayCleanupDialog([("R1", "relay_1")], send=lambda _attr: True)
        dialog._on_attempted(1, 1, "R1", True)
        dialog._on_attempted(1, 1, "R1", True)
        self.assertEqual(dialog.bar.value(), 1)
        self.assertEqual(dialog._verified, 1)

    def test_46_of_83_relays_displays_mathematically_correct_percentage(self):
        relays = [(f"R{i + 1}", f"relay_{i + 1}") for i in range(83)]
        dialog = AbortRelayCleanupDialog(relays, send=lambda _attr: True)
        dialog._on_attempted(46, 83, "R46", True)
        self.assertEqual(dialog.bar.maximum(), 83)
        self.assertEqual(dialog.bar.value(), 46)
        self.assertEqual(dialog.pct_lbl.text(), "55%")
        self.assertIn("46/83", dialog.status_lbl.text())

    def test_finalization_is_an_explicit_progress_stage(self):
        finalized = []
        dialog = AbortRelayCleanupDialog(
            [("R1", "relay_1")], send=lambda _attr: True,
            finalize=lambda: finalized.append(True),
        )
        dialog._worker.start()
        self.assertTrue(dialog._worker.wait(3000))
        self.app.processEvents()
        self.assertEqual(finalized, [True])
        self.assertEqual(dialog.bar.maximum(), 1)
        self.assertEqual(dialog.bar.value(), 1)
        self.assertEqual(dialog.pct_lbl.text(), "100%")

    def test_failed_finalization_is_terminal_but_marked_incomplete(self):
        dialog = AbortRelayCleanupDialog(
            [("R1", "relay_1")], send=lambda _attr: True,
            finalize=lambda: False,
        )
        dialog._worker.start()
        self.assertTrue(dialog._worker.wait(3000))
        self.app.processEvents()
        self.assertEqual(dialog.bar.value(), dialog.bar.maximum())
        self.assertEqual(dialog.pct_lbl.text(), "100% (incomplete)")
        self.assertEqual(dialog.failed, ["Final cleanup"])
        self.assertEqual(dialog.badge._state, "fail")


if __name__ == "__main__":
    unittest.main()
