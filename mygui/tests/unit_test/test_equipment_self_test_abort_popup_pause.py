"""Abort-decision pause and popup deferral for Equipment Self Test."""

import os
import threading
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QDialog

from screens import equipment_self_check_screen as equipment


class _Popup:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.finished = Mock()
        self.visible = False

    def setWindowModality(self, *_args):
        pass

    def setWindowFlags(self, *_args):
        pass

    def windowFlags(self):
        return 0

    def show(self):
        self.visible = True

    def raise_(self):
        pass

    def activateWindow(self):
        pass


class EquipmentSelfTestAbortPopupPauseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_dialog(self):
        dialog = equipment.SelfTestDialog.__new__(equipment.SelfTestDialog)
        QDialog.__init__(dialog)
        dialog._abort_requested = False
        dialog._abort_decision_pending = False
        dialog._deferred_popup_requests = []
        dialog._active_operator_popups = []
        dialog._worker = Mock()
        dialog._worker._execution_gate = threading.Event()
        dialog._worker._execution_gate.set()
        dialog._worker._pause_ack_event = threading.Event()
        dialog._worker._operator_event = threading.Event()
        dialog._worker.abort_event = threading.Event()
        return dialog

    def test_worker_does_not_advance_while_abort_decision_is_pending(self):
        worker = equipment.SelfTestWorker.__new__(equipment.SelfTestWorker)
        worker.abort_event = threading.Event()
        worker._execution_gate = threading.Event()
        worker._execution_gate.set()
        worker._pause_ack_event = threading.Event()
        reached_next_operation = threading.Event()

        def sequence():
            worker.check_abort()
            reached_next_operation.set()

        worker._execution_gate.clear()
        thread = threading.Thread(target=sequence)
        thread.start()
        self.assertTrue(worker._pause_ack_event.wait(1))
        self.assertFalse(reached_next_operation.is_set())
        worker._execution_gate.set()
        thread.join(1)
        self.assertTrue(reached_next_operation.is_set())

    def test_running_operation_finishes_before_pause_ack_and_next_step_is_blocked(self):
        worker = equipment.SelfTestWorker.__new__(equipment.SelfTestWorker)
        worker.abort_event = threading.Event()
        worker._execution_gate = threading.Event()
        worker._execution_gate.set()
        worker._pause_ack_event = threading.Event()
        operation_started = threading.Event()
        finish_operation = threading.Event()
        next_step_started = threading.Event()

        def sequence():
            operation_started.set()
            finish_operation.wait()
            worker.check_abort()
            next_step_started.set()

        thread = threading.Thread(target=sequence)
        thread.start()
        self.assertTrue(operation_started.wait(1))
        worker._execution_gate.clear()
        self.assertFalse(worker._pause_ack_event.wait(0.05))
        finish_operation.set()
        self.assertTrue(worker._pause_ack_event.wait(1))
        self.assertFalse(next_step_started.is_set())
        worker._execution_gate.set()
        thread.join(1)
        self.assertTrue(next_step_started.is_set())

    def test_confirmation_is_not_shown_until_worker_acknowledges_pause(self):
        dialog = self.make_dialog()
        dialog._abort_decision_pending = True
        dialog._abort_requested = False
        dialog._abort_confirmation_shown = False
        dialog._abort_confirmation_timer = Mock()
        dialog._show_abort_confirmation = Mock()
        dialog._poll_abort_pause_acknowledgement()
        dialog._show_abort_confirmation.assert_not_called()
        dialog._worker._pause_ack_event.set()
        dialog._poll_abort_pause_acknowledgement()
        dialog._show_abort_confirmation.assert_called_once_with()
        dialog._poll_abort_pause_acknowledgement()
        dialog._show_abort_confirmation.assert_called_once_with()

    def test_popup_request_is_deferred_then_displayed_once_with_original_actions(self):
        dialog = self.make_dialog()
        dialog._abort_decision_pending = True
        callback = Mock()
        request = ("title", "original message", "image.png", "yes_no", {"x": 1}, callback)
        popup_type = Mock(side_effect=_Popup)
        with patch.object(equipment, "OperatorInfoPopup", popup_type):
            dialog._show_queued_popup(*request)
            popup_type.assert_not_called()
            dialog._resume_after_abort_cancelled([])
            popup_type.assert_called_once_with(
                title="title", message="original message", image_path="image.png",
                buttons="yes_no", parent=dialog,
            )
            popup = dialog._active_operator_popups[0]
            self.assertTrue(popup.visible)
            self.assertEqual(popup.kwargs["buttons"], "yes_no")

    def test_abort_confirmation_cancel_releases_gate_once_and_flushes_fifo(self):
        dialog = self.make_dialog()
        dialog._abort_decision_pending = True
        dialog._worker._execution_gate.clear()
        dialog._worker._pause_ack_event.clear()
        dialog._deferred_popup_requests = [("queued", ("one",)), ("operator", ("two",))]
        dispatched = []
        dialog._dispatch_popup_request = lambda kind, args: dispatched.append((kind, args))
        dialog._resume_after_abort_cancelled([])
        dialog._flush_deferred_popup_requests()
        dialog._resume_after_abort_cancelled([])
        self.assertTrue(dialog._worker._execution_gate.is_set())
        self.assertEqual(dispatched, [("queued", ("one",)), ("operator", ("two",))])

    def test_confirmed_abort_discards_deferred_callbacks_and_keeps_worker_gated(self):
        dialog = self.make_dialog()
        dialog._abort_decision_pending = True
        dialog._worker._execution_gate.clear()
        dialog._worker._pause_ack_event.clear()
        callback = Mock()
        dialog._deferred_popup_requests = [("queued", ("message", callback))]
        dialog._abort_requested = True
        dialog._deferred_popup_requests.clear()
        dialog._complete_queued_popup(callback, 1, None)
        self.assertEqual(dialog._deferred_popup_requests, [])
        self.assertFalse(dialog._worker._execution_gate.is_set())
        callback.assert_not_called()

    def test_popup_queued_before_abort_but_delivered_after_confirmation_is_suppressed(self):
        dialog = self.make_dialog()
        dialog._abort_requested = True
        with patch.object(equipment, "OperatorInfoPopup") as popup_type:
            dialog._show_queued_popup("late", "stale", None, "ok", None, Mock())
        popup_type.assert_not_called()
        self.assertEqual(dialog._deferred_popup_requests, [])

    def test_close_event_during_pending_abort_cannot_resume_worker(self):
        dialog = self.make_dialog()
        dialog._abort_decision_pending = True
        dialog._abort_requested = False
        dialog._worker._execution_gate.clear()
        dialog._worker._pause_ack_event.clear()
        dialog._active_operator_popups = []
        dialog.test_completed = False
        event = Mock()
        dialog.closeEvent(event)
        event.ignore.assert_called_once()
        self.assertFalse(dialog._worker._execution_gate.is_set())
        self.assertTrue(dialog._abort_decision_pending)

    def test_popup_arriving_during_abort_is_held_and_not_duplicated_on_cancel(self):
        dialog = self.make_dialog()
        dialog._abort_decision_pending = True
        args = ("title", "message", None, "ok", None, None)
        popup_type = Mock(side_effect=_Popup)
        with patch.object(equipment, "OperatorInfoPopup", popup_type):
            dialog._show_queued_popup(*args)
            self.assertEqual(len(dialog._deferred_popup_requests), 1)
            dialog._resume_after_abort_cancelled([])
            self.assertEqual(len(dialog._active_operator_popups), 1)
            self.assertTrue(dialog._active_operator_popups[0].visible)
            popup_type.assert_called_once()


if __name__ == "__main__":
    unittest.main()
