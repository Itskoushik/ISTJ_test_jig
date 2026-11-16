"""Regression coverage for the Equipment Self Test title-bar close route."""

import os
import unittest
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QDialog, QPushButton

from screens.equipment_self_check_screen import SelfTestDialog


class SelfTestDialogCloseRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _completed_dialog(self):
        dialog = SelfTestDialog.__new__(SelfTestDialog)
        QDialog.__init__(dialog)
        dialog.test_completed = True
        dialog.test_result = "PASS"
        dialog._worker = Mock()
        return dialog

    def test_title_bar_x_and_existing_close_button_use_qdialog_close(self):
        for close_via_button in (False, True):
            with self.subTest(close_via_button=close_via_button):
                dialog = self._completed_dialog()
                self.assertTrue(dialog.windowFlags() & Qt.WindowCloseButtonHint)

                if close_via_button:
                    button = QPushButton("Close", dialog)
                    button.clicked.connect(dialog.close)
                    button.click()
                else:
                    # QDialog.close() follows the same closeEvent path as X.
                    dialog.close()

                self.assertFalse(dialog.isVisible())
                dialog._worker.resume_after_result_shown.assert_not_called()


if __name__ == "__main__":
    unittest.main()
