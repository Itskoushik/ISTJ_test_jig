"""Mocked operator-assisted recovery tests for Equipment Self Check PSU loss."""

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import unittest
from threading import Event
from types import SimpleNamespace

from PyQt5.QtCore import QObject, pyqtSignal
from PyQt5.QtWidgets import QApplication, QLabel, QPushButton

from core.test_abort import TestAbortRequested
from psu.psu_automation import PSUAutomation, PSUAutomationHost
from psu.self_test_psu_host import SelfTestPSUHost
from screens.equipment_self_check_screen import PSURecoveryDialog


_APP = QApplication.instance() or QApplication([])


class _Worker(QObject):
    log_signal = pyqtSignal(str, bool)
    psu_recovery_popup_signal = pyqtSignal(object)
    psu_recovery_abort_signal = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.abort_event = Event()
        self._psu_abort_ack_event = Event()
        self._psu_abort_signal_connected = False
        self._psu_popup_signal_connected = True
        self.logs = []
        self.log_signal.connect(lambda message, error: self.logs.append((message, error)))
        self.psu = SimpleNamespace(bind_session=self._bind)
        self.bound = None

    def _bind(self, handle, manager=None, **kwargs):
        self.bound = (handle, manager, kwargs)

    def is_aborted(self):
        return self.abort_event.is_set()


class _Monitor:
    def __init__(self, outcomes):
        self.outcomes = iter(outcomes)
        self.calls = []
        self._last_psu_recovery_failure_reason = None
        self._psu_lock = object()
        self.manager = object()
        self.session = SimpleNamespace(
            connected=False, handle=None, resource_manager=self.manager,
            resource_manager_owner="DeviceMonitor", io_lock=self._psu_lock,
            generation=0,
        )
        self.registry = SimpleNamespace(get=lambda _name: self.session)

    def recover_psu_for_active_self_test(self, stale, error):
        self.calls.append((stale, error))
        outcome = next(self.outcomes)
        if isinstance(outcome, Exception):
            self._last_psu_recovery_failure_reason = f"{type(outcome).__name__}: {outcome}"
            return False
        if outcome is False:
            self._last_psu_recovery_failure_reason = "No matching Rigol DP832 was found."
            return False
        self.session.connected = True
        self.session.handle = outcome
        self.session.generation += 1
        return True


class EquipmentPSUOperatorRecoveryTests(unittest.TestCase):
    def _host(self, outcomes):
        worker = _Worker()
        monitor = _Monitor(outcomes)
        worker._monitor = monitor
        worker.psu.bind_session = worker._bind
        return worker, monitor, SelfTestPSUHost(worker)

    def test_automatic_targeted_recovery_success_does_not_show_popup(self):
        replacement = object()
        worker, monitor, host = self._host([replacement])
        popups = []
        worker.psu_recovery_popup_signal.connect(popups.append)

        self.assertTrue(host.recover_psu_session(object(), OSError("VI_ERROR_IO")))

        self.assertEqual(len(monitor.calls), 1)
        self.assertEqual(popups, [])
        self.assertIs(worker.bound[0], replacement)
        self.assertEqual(worker.logs[-1], (
            "[PSU] Connection restored. Resuming the interrupted operation.", False,
        ))

    def test_failed_auto_attempt_waits_for_retry_and_rebinds_validated_registry_session(self):
        replacement = object()
        worker, monitor, host = self._host([False, replacement])
        received = []

        def retry(request):
            received.append(request)
            request.choose_retry()

        worker.psu_recovery_popup_signal.connect(retry)
        self.assertTrue(host.recover_psu_session(object(), OSError("VI_ERROR_IO")))

        self.assertEqual(len(monitor.calls), 2)
        self.assertEqual(len(received), 1)
        self.assertIs(worker.bound[0], replacement)
        self.assertIs(worker.bound[1], monitor.manager)
        self.assertFalse(received[0]._closed.is_set())  # UI acknowledges after closing.

    def test_failed_automatic_recovery_keeps_raw_visa_detail_out_of_operator_log(self):
        replacement = object()
        worker, _monitor, host = self._host([False, replacement])
        requests = []

        def operator_retry(request):
            requests.append(request)
            request.choose_retry()

        worker.psu_recovery_popup_signal.connect(operator_retry)
        self.assertTrue(host.recover_psu_session(
            object(), OSError("VI_ERROR_RSRC_NFOUND: resource not present"),
        ))

        self.assertEqual(len(requests), 1)
        self.assertIn("No matching Rigol DP832", requests[0].failure_reason)
        self.assertTrue(worker.logs)
        self.assertTrue(all(not is_error for _message, is_error in worker.logs))
        self.assertFalse(any("VI_ERROR" in message for message, _error in worker.logs))
        self.assertTrue(any("Automatic recovery was unsuccessful" in message
                            for message, _error in worker.logs))

    def test_failed_retries_keep_same_request_open_and_update_failure_until_success(self):
        replacement = object()
        worker, monitor, host = self._host([False, False, replacement])
        requests = []

        def on_request(request):
            requests.append(request)
            request.status_changed.connect(
                lambda status, _detail, r=request:
                    r.choose_retry() if status.startswith("PSU is still unavailable") else None
            )
            request.choose_retry()

        worker.psu_recovery_popup_signal.connect(on_request)
        self.assertTrue(host.recover_psu_session(object(), OSError("VI_ERROR_IO")))

        self.assertEqual(len(monitor.calls), 3)
        self.assertEqual(len(requests), 1)
        self.assertIs(worker.bound[0], replacement)

    def test_cancel_runs_existing_abort_signal_and_raises_abort(self):
        worker, monitor, host = self._host([False])
        worker._psu_abort_signal_connected = True

        def cancel(request):
            request.choose_cancel()

        def begin_abort():
            worker.abort_event.set()
            worker._psu_abort_ack_event.set()

        worker.psu_recovery_popup_signal.connect(cancel)
        worker.psu_recovery_abort_signal.connect(begin_abort)
        with self.assertRaises(TestAbortRequested):
            host.recover_psu_session(object(), OSError("VI_ERROR_IO"))
        self.assertEqual(len(monitor.calls), 1)
        self.assertTrue(worker.abort_event.is_set())

    def test_popup_has_required_actions_and_x_cancels(self):
        from psu.self_test_psu_host import PSURecoveryRequest
        request = PSURecoveryRequest("VisaIOError: VI_ERROR_IO on *CLS")
        popup = PSURecoveryDialog(request)
        labels = [button.text() for button in popup.findChildren(QPushButton)]
        self.assertIn("Retry Connection", labels)
        self.assertIn("Cancel Self Check", labels)
        buttons_layout = popup.layout().itemAt(popup.layout().count() - 1).layout()
        self.assertIs(buttons_layout.itemAt(0).widget(), popup.retry_button)
        self.assertIsNotNone(buttons_layout.itemAt(1).spacerItem())
        self.assertIs(buttons_layout.itemAt(2).widget(), popup.cancel_button)
        self.assertEqual(popup.retry_button.minimumHeight(), popup.cancel_button.minimumHeight())
        self.assertEqual(popup.retry_button.height(), popup.cancel_button.height())
        self.assertEqual(popup.retry_button.height(), 40)
        self.assertIn("Rigol DP832", popup.findChildren(QLabel)[1].text())
        self.assertFalse(popup.detail_label.isVisible())
        self.assertNotIn("VI_ERROR_IO", popup.status_label.text())
        popup._status_changed(
            "PSU is still unavailable. Correct the connection and retry.",
            "VisaIOError: VI_ERROR_RSRC_NFOUND (resource address detail)",
        )
        self.assertNotIn("VI_ERROR_RSRC_NFOUND", popup.status_label.text())
        self.assertNotIn("VI_ERROR_RSRC_NFOUND", popup.detail_label.text())
        finished = []
        popup.finished.connect(finished.append)
        popup.close()
        self.assertEqual(request._action, "cancel")
        self.assertEqual(finished, [0])

    def test_popup_disables_retry_while_recovery_is_in_progress(self):
        from psu.self_test_psu_host import PSURecoveryRequest
        request = PSURecoveryRequest("No matching Rigol DP832 was found.")
        popup = PSURecoveryDialog(request)
        retry = next(button for button in popup.findChildren(QPushButton)
                     if button.text() == "Retry Connection")
        popup._retry()
        self.assertFalse(retry.isEnabled())
        self.assertEqual(request._action, "retry")
        popup._status_changed("PSU is still unavailable. Correct the connection and retry.",
                              "No matching DP832 found")
        self.assertTrue(retry.isEnabled())
        self.assertNotIn("No matching DP832 found", popup.findChildren(QLabel)[-1].text())
        self.assertFalse(popup.detail_label.isVisible())
        popup.deleteLater()

    def test_cls_resumes_same_channel_configuration_after_validated_recovery(self):
        events = []

        class Host(PSUAutomationHost):
            def __init__(self):
                self.psu = None
                self.recovery_calls = 0

            def log(self, *_args):
                pass

            def is_aborted(self):
                return False

            def request_operator_ack(self, *_args):
                raise AssertionError("unexpected prompt")

            def on_reconnect_failed(self):
                raise AssertionError("unexpected abort")

            def recover_psu_session(self, stale, error):
                self.recovery_calls += 1
                if self.psu.psu_lock._is_owned():
                    raise AssertionError("recovery ran while holding PSU I/O lock")
                self.psu.bind_session(replacement, object(), owner="DeviceMonitor")
                return True

        class Stale:
            resource_name = "USB::DP832"

            def write(self, command):
                events.append(("stale", command))
                raise OSError("VI_ERROR_IO")

        class Replacement:
            resource_name = "USB::DP832"

            def write(self, command):
                events.append(("write", command))

            def query(self, command):
                events.append(("query", command))
                return "ON"

        replacement = Replacement()
        host = Host()
        psu = PSUAutomation(host)
        host.psu = psu
        psu.bind_session(Stale())

        self.assertTrue(psu.configure_channel(1, 14.0, 1.0))

        self.assertEqual(host.recovery_calls, 1)
        self.assertEqual(events, [
            ("stale", "*CLS"),
            ("write", "*CLS"),
            ("write", "SOUR1:VOLT 14.0"),
            ("write", "SOUR1:CURR 1.0"),
            ("write", "SOUR1:CURR:PROT 1.2"),
            ("write", "SOUR1:CURR:PROT:STAT ON"),
            ("write", ":OUTP CH1,ON"),
            ("query", ":OUTP? CH1"),
        ])


if __name__ == "__main__":
    unittest.main()
