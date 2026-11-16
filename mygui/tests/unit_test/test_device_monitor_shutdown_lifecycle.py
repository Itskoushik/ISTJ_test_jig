"""Deterministic, hardware-free tests for asynchronous monitor shutdown."""

import os
import threading
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QEventLoop, QThread, QTimer
from PyQt5.QtWidgets import QApplication

from devices.device_monitor import DeviceMonitor, _DeviceReconnectThread, _DeviceRemovalThread
from devices.instrument_registry import InstrumentRegistry
from devices.device_types import DeviceType
from core.stm32_commands import STM32RelayController


class _BlockedJob(QThread):
    def __init__(self):
        super().__init__()
        self.job_id = "blocked-test-job"
        self.operation = "reconnect"
        self.ui_name = "PSU (Power Supply)"
        self.lifecycle_generation = 0
        self.device_generation = 0
        self.cancel_event = threading.Event()
        self.state = "running"
        self.error = None
        self.entered = threading.Event()
        self.release = threading.Event()

    def run(self):
        self.entered.set()
        self.release.wait()
        self.state = "cancelled"


class _BlockedRemovalMonitor(DeviceMonitor):
    def __init__(self, registry):
        super().__init__(registry=registry)
        self.removal_entered = threading.Event()
        self.removal_release = threading.Event()

    def _remove_dead_listener(self, _dtype):
        self.removal_entered.set()
        self.removal_release.wait()
        return True


class DeviceMonitorShutdownLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.previous_stm_registry = STM32RelayController._session_registry
        STM32RelayController.register_session_registry(None)

    def tearDown(self):
        STM32RelayController.register_session_registry(self.previous_stm_registry)

    def _wait_for_shutdown(self, monitor, timeout_ms=2500):
        loop = QEventLoop()
        outcomes = []
        monitor.shutdown_completed.connect(lambda ok, why: (outcomes.append((ok, why)), loop.quit()))
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        timer.start(timeout_ms)
        if monitor.shutdown_pending:
            loop.exec_()
        timer.stop()
        self.assertTrue(outcomes, "monitor shutdown did not complete")
        self.assertEqual(outcomes[-1], (True, ""))

    def test_reconnect_worker_is_retained_until_actual_finished_and_shutdown_is_async(self):
        monitor = DeviceMonitor(registry=InstrumentRegistry())
        job = _BlockedJob()
        job.lifecycle_generation = monitor._lifecycle_generation
        job.device_generation = 0
        monitor._reconnect_jobs["PSU (Power Supply)"] = job
        job.finished.connect(monitor._on_monitor_job_finished)
        job.start()
        self.assertTrue(job.entered.wait(1.0))

        self.assertTrue(monitor.stop_all())
        self.assertTrue(monitor.shutdown_pending)
        self.assertTrue(job.cancel_event.is_set())
        self.assertIs(monitor._reconnect_jobs.get("PSU (Power Supply)"), job)
        self.assertFalse(monitor._poll_reconnect())

        job.release.set()
        self._wait_for_shutdown(monitor)
        self.assertNotIn("PSU (Power Supply)", monitor._reconnect_jobs)
        self.assertFalse(monitor.shutdown_pending)

    def test_repeated_shutdown_is_idempotent_and_stale_publication_is_rejected(self):
        registry = InstrumentRegistry()
        original = object()
        registry.publish("dmm", original)
        monitor = DeviceMonitor(registry=registry)
        job = _BlockedJob()
        job.ui_name = "DMM (Digital Multimeter)"
        job.job_id = "job-1"
        job.registry_generation = registry.get("dmm").generation
        job.lifecycle_generation = monitor._lifecycle_generation
        job.device_generation = 0
        monitor._reconnect_jobs[job.ui_name] = job
        monitor._recovery_context.job = job

        self.assertTrue(monitor.stop_all())
        generation = registry.get("dmm").generation
        self.assertFalse(monitor.stop_all())
        self.assertEqual(registry.get("dmm").generation, generation)
        self.assertIsNone(monitor.publish_session("dmm", object()))
        self.assertIs(registry.get("dmm").handle, original)

        monitor._reconnect_jobs.clear()
        del monitor._recovery_context.job
        job.release.set()
        self._wait_for_shutdown(monitor)

    def test_new_recovery_scheduling_is_rejected_while_shutdown_pending(self):
        monitor = DeviceMonitor(registry=InstrumentRegistry())
        job = _BlockedJob()
        job.lifecycle_generation = monitor._lifecycle_generation
        monitor._reconnect_jobs["PSU (Power Supply)"] = job
        job.finished.connect(monitor._on_monitor_job_finished)
        job.start()
        self.assertTrue(job.entered.wait(1.0))

        self.assertTrue(monitor.stop_all())
        before = dict(monitor._reconnect_jobs)
        monitor._disconnected_devices.add("DMM (Digital Multimeter)")
        monitor._poll_reconnect()
        self.assertEqual(monitor._reconnect_jobs, before)

        job.release.set()
        self._wait_for_shutdown(monitor)

    def test_apx_monitor_attempt_uses_shared_recovery_inline_in_device_job(self):
        from devices import apx_analyzer

        registry = InstrumentRegistry()
        previous_registry = apx_analyzer.APX_SESSION_OWNER._registry
        previous_state = apx_analyzer.APX_SESSION_OWNER.snapshot()
        previous_stm_registry = STM32RelayController._session_registry
        monitor = DeviceMonitor(registry=registry)
        handle = MagicMock(name="validated APx proxy")
        try:
            apx_analyzer.APX_SESSION_OWNER.bind_registry(registry)
            apx_analyzer.set_apx(handle)
            with patch(
                "devices.apx_analyzer.reconnect_apx_session",
                return_value=(True, handle, "mock session ready"),
            ) as recover, patch(
                "devices.device_monitor._ApxReconnectThread",
                side_effect=AssertionError("monitor must not start a nested APx worker"),
            ), patch.object(monitor, "_ensure_audio_listener", return_value=True) as listener:
                self.assertTrue(monitor._try_reconnect_apx())

            recover.assert_called_once_with(
                settle_seconds=7.0,
                should_abort=monitor._recovery_cancelled,
                force_refresh=False,
            )
            self.assertIs(registry.get("audio_analyzer").handle, handle)
            listener.assert_called_once_with()
        finally:
            monitor.stop_all()
            apx_analyzer.APX_SESSION_OWNER._state = apx_analyzer.APxSessionState(**vars(previous_state))
            apx_analyzer.APX_SESSION_OWNER._registry = previous_registry
            apx_analyzer.apx = previous_state.handle
            STM32RelayController.register_session_registry(previous_stm_registry)

    def test_apx_device_job_remains_active_until_shared_recovery_returns(self):
        from devices import apx_analyzer

        registry = InstrumentRegistry()
        previous_registry = apx_analyzer.APX_SESSION_OWNER._registry
        previous_state = apx_analyzer.APX_SESSION_OWNER.snapshot()
        previous_stm_registry = STM32RelayController._session_registry
        monitor = DeviceMonitor(registry=registry)
        ui_name = "Audio Analyzer"
        handle = MagicMock(name="validated APx proxy")
        entered = threading.Event()
        release = threading.Event()
        try:
            apx_analyzer.APX_SESSION_OWNER.bind_registry(registry)
            monitor._reconnect_generations[ui_name] = 4
            monitor._disconnected_devices.add(ui_name)
            job = _DeviceReconnectThread(
                monitor, ui_name, 4,
                lifecycle_generation=monitor._lifecycle_generation,
                registry_generation=registry.get("audio_analyzer").generation,
            )
            monitor._reconnect_jobs[ui_name] = job

            def held_recovery(**_kwargs):
                entered.set()
                release.wait(2.0)
                apx_analyzer.set_apx(handle)
                return True, handle, "mock session ready"

            with patch(
                "devices.apx_analyzer.reconnect_apx_session",
                side_effect=held_recovery,
            ), patch(
                "devices.device_monitor._ApxReconnectThread",
                side_effect=AssertionError("nested APx worker must not be created"),
            ), patch.object(monitor, "_ensure_audio_listener", return_value=True):
                job.start()
                self.assertTrue(entered.wait(1.0))
                self.assertTrue(job.isRunning())
                self.assertEqual(job.state, "recovering")
                self.assertIs(monitor._reconnect_jobs[ui_name], job)
                release.set()
                self.assertTrue(job.wait(2000))

            self.assertEqual(job.state, "reconnected")
            self.assertTrue(registry.get("audio_analyzer").connected)
            self.assertIs(registry.get("audio_analyzer").handle, handle)
        finally:
            release.set()
            monitor.stop_all()
            apx_analyzer.APX_SESSION_OWNER._state = apx_analyzer.APxSessionState(**vars(previous_state))
            apx_analyzer.APX_SESSION_OWNER._registry = previous_registry
            apx_analyzer.apx = previous_state.handle
            STM32RelayController.register_session_registry(previous_stm_registry)

    def test_removal_worker_keeps_handle_ownership_until_safe_close_finishes(self):
        registry = InstrumentRegistry()
        handle = MagicMock()
        registry.publish("dmm", handle, resource_name="MOCK::DMM")
        registry.mark_disconnected("dmm", "mock removal")
        monitor = _BlockedRemovalMonitor(registry)
        job = _DeviceRemovalThread(
            monitor, "DMM (Digital Multimeter)", DeviceType.DMM,
            "dmm", handle,
        )
        monitor._removal_jobs[job.ui_name] = job
        job.finished.connect(monitor._on_monitor_job_finished)
        job.start()
        self.assertTrue(monitor.removal_entered.wait(1.0))

        self.assertTrue(monitor.stop_all())
        self.assertTrue(monitor.shutdown_pending)
        self.assertIs(monitor._removal_jobs.get(job.ui_name), job)
        handle.close.assert_not_called()

        monitor.removal_release.set()
        self._wait_for_shutdown(monitor)
        handle.close.assert_called_once_with()
        self.assertNotIn(job.ui_name, monitor._removal_jobs)


if __name__ == "__main__":
    unittest.main()
