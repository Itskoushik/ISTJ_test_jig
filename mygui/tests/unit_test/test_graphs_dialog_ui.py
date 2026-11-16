import os
import math
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QCoreApplication
from PyQt5.QtWidgets import QApplication, QPushButton

from dialogs.graphs_dialog import GraphsDialog


class GraphsDialogUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app = QApplication.instance()
        if app is None and QCoreApplication.instance() is not None:
            raise unittest.SkipTest("A core-only Qt application is already active")
        cls.app = app or QApplication([])

    def test_existing_modes_group_units_and_live_refresh_reuses_plot_items(self):
        history = [
            ("12:00:00", "Voltage: -2V PASS", False),
            ("12:00:01", "Voltage: 500mV FAIL", True),
            ("12:00:02", "Resistance: 10mΩ FAIL", True),
            ("12:00:03", "Resistance: 1MΩ PASS", False),
            ("12:00:04", "Audio: 0.2Vrms PASS", False),
            ("12:00:05", "Audio: 350mVrms FAIL", True),
        ]
        dialog = GraphsDialog(logs_history=history)
        self.addCleanup(dialog.close)
        self.assertEqual(4, dialog.mode_combo.count())

        for mode, expected_groups in ((0, 1), (1, 1), (2, 1), (3, 3)):
            dialog.mode_combo.setCurrentIndex(mode)
            dialog._refresh()
            self.assertEqual(expected_groups, len(dialog._plot_groups))

        dialog.mode_combo.setCurrentIndex(3)
        dialog._refresh()
        existing = {
            unit: (items["plot"], items["curve"], items["pass"], items["fail"])
            for unit, items in dialog._plot_groups.items()
        }
        history.append(("12:00:06", "Voltage: -3V PASS", False))
        dialog._refresh()
        self.assertEqual(set(existing), set(dialog._plot_groups))
        for unit, previous in existing.items():
            current = dialog._plot_groups[unit]
            self.assertIs(previous[0], current["plot"])
            self.assertIs(previous[1], current["curve"])
            self.assertIs(previous[2], current["pass"])
            self.assertIs(previous[3], current["fail"])
        self.assertEqual("o", dialog._plot_groups["V"]["pass"].opts["symbol"])
        self.assertEqual("x", dialog._plot_groups["V"]["fail"].opts["symbol"])
        self.assertIn("PASS", dialog.legend_label.text())
        self.assertIn("FAIL", dialog.legend_label.text())
        self.assertIn("Voltage", dialog.legend_label.text())

    def test_empty_single_point_constant_negative_and_large_values(self):
        history = []
        dialog = GraphsDialog(logs_history=history)
        self.addCleanup(dialog.close)
        self.assertEqual({}, dialog._plot_groups)
        self.assertIn("No matching measurements yet", dialog.legend_label.text())

        history.append(("12:00:00", "Long Measurement Name & More: -1e-200V PASS", False))
        dialog._refresh()
        self.assertEqual(1, len(dialog._plot_groups))
        self.assertIn("Long Measurement Name &amp; More", dialog.legend_label.text())
        plot = dialog._plot_groups["V"]["plot"]
        y_range = plot.viewRange()[1]
        self.assertTrue(all(math.isfinite(value) for value in y_range))
        self.assertLess(y_range[0], y_range[1])

        history.append(("12:00:01", "Same Reading: -1e-200V PASS", False))
        dialog._refresh()
        y_range = plot.viewRange()[1]
        self.assertTrue(all(math.isfinite(value) for value in y_range))
        self.assertLess(y_range[0], y_range[1])

        history.append(("12:00:02", "Large Reading: 1e308V FAIL", True))
        dialog._refresh()
        y_range = plot.viewRange()[1]
        self.assertTrue(all(math.isfinite(value) for value in y_range))

    def test_refresh_and_close_buttons_keep_their_actions_and_closed_signal(self):
        dialog = GraphsDialog(logs_history=[])
        self.addCleanup(dialog.close)
        buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
        refresh = next(button for label, button in buttons.items() if "Refresh" in label)
        close = next(button for label, button in buttons.items() if "Close" in label)
        dialog.logs_history.append(("12:00:00", "Voltage: 2V PASS", False))
        refresh.click()
        self.assertEqual(1, len(dialog._plot_groups))

        closed = []
        dialog.closed.connect(lambda: closed.append(True))
        close.click()
        self.app.processEvents()
        self.assertEqual([True], closed)
        self.assertFalse(dialog._timer.isActive())
        dialog.close()
        self.app.processEvents()
        self.assertEqual([True], closed)


if __name__ == "__main__":
    unittest.main()
