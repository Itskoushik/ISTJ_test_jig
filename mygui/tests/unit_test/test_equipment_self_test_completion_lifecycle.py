"""Terminal-state guards for Equipment Self Test completion versus Abort."""

import os
import unittest
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QDialog, QPushButton

from screens.equipment_self_check_screen import SelfTestDialog, SelfTestWorker


class EquipmentSelfTestCompletionLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_worker(self):
        return SelfTestWorker("PSU (Power Supply)", False, [], [], monitor=None)

    def test_active_abort_can_be_claimed_once(self):
        worker = self.make_worker()
        self.assertTrue(worker.request_abort())
        self.assertFalse(worker.request_abort())
        self.assertEqual(worker.lifecycle_state(), worker.LIFECYCLE_ABORT_REQUESTED)
        self.assertTrue(worker.abort_event.is_set())

    def test_completion_cleanup_and_ui_finalization_are_terminal(self):
        worker = self.make_worker()
        self.assertEqual(worker._begin_worker_cleanup(), worker.LIFECYCLE_COMPLETION_CLEANUP)
        self.assertFalse(worker.request_abort())
        worker._finish_worker_cleanup()
        self.assertEqual(worker.lifecycle_state(), worker.LIFECYCLE_COMPLETION_READY)
        worker.mark_ui_completed(passed=True)
        self.assertEqual(worker.lifecycle_state(), worker.LIFECYCLE_COMPLETED)
        self.assertFalse(worker.request_abort())
        self.assertFalse(worker.abort_event.is_set())

    def test_late_abort_handler_does_not_start_abort_cleanup(self):
        worker = self.make_worker()
        worker._begin_worker_cleanup()

        dialog = SelfTestDialog.__new__(SelfTestDialog)
        QDialog.__init__(dialog)
        dialog._worker = worker
        dialog._abort_requested = False
        dialog._abort_decision_pending = False
        dialog._abort_confirmation_timer = None
        dialog.close_btn = QPushButton("Finalizing...", dialog)
        dialog._show_finalizing_state = Mock()
        dialog._append = Mock()
        dialog._run_abort_relay_cleanup = Mock()

        self.assertFalse(dialog._begin_cooperative_abort())
        dialog._run_abort_relay_cleanup.assert_not_called()
        dialog._append.assert_not_called()
        self.assertFalse(worker.abort_event.is_set())
        self.assertFalse(dialog._abort_requested)

    def test_close_during_completion_cleanup_does_not_open_abort_confirmation(self):
        worker = self.make_worker()
        worker._begin_worker_cleanup()
        dialog = SelfTestDialog.__new__(SelfTestDialog)
        QDialog.__init__(dialog)
        dialog._worker = worker
        dialog.test_completed = False
        dialog._abort_requested = False
        dialog._abort_decision_pending = False
        dialog._show_finalizing_state = Mock()
        event = Mock()

        dialog.closeEvent(event)

        event.ignore.assert_called_once()
        dialog._show_finalizing_state.assert_called_once()
        self.assertFalse(dialog._abort_decision_pending)
        self.assertFalse(worker.abort_event.is_set())

    def test_old_lifecycle_callback_is_ignored(self):
        dialog = SelfTestDialog.__new__(SelfTestDialog)
        QDialog.__init__(dialog)
        dialog._worker = Mock(run_generation="current")
        dialog._show_finalizing_state = Mock()
        dialog._abort_decision_pending = False
        dialog._abort_requested = False
        dialog._on_worker_lifecycle(
            SelfTestWorker.LIFECYCLE_COMPLETION_CLEANUP, "previous"
        )
        dialog._show_finalizing_state.assert_not_called()

    def test_each_worker_run_has_an_independent_generation(self):
        first = self.make_worker()
        second = self.make_worker()
        self.assertNotEqual(first.run_generation, second.run_generation)


if __name__ == "__main__":
    unittest.main()
