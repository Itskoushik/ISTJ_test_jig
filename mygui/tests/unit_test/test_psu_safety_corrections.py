"""Mocked regressions for atomic PSU I/O, abort monitor coordination and shutdown readback."""

import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication
from devices.device_monitor import DeviceMonitor
from devices.device_listeners import PSUListener, STM32Listener
from psu.psu_threads import VoltageMonitorThread
from screens import full_test_screen, single_test_interface
from devices.power_supply import check_current_ch1, check_current_ch3
from psu.psu_transactions import run_psu_transaction
from psu.psu_helpers import ensure_psu_channel_off, turn_on_psu_channel
from core.worker_coordination import acquire_reconnect_lock
import main3


def _screen_for_full_shutdown(instrument):
    owner = SimpleNamespace(psu_inst=instrument, psu_lock=threading.RLock())
    screen = SimpleNamespace(
        psu_owner=None, psu_inst=instrument, psu_lock=owner.psu_lock,
        _psu_shutdown_lock=threading.Lock(), rm=object(),
    )
    screen._psu_transaction = full_test_screen.FullTestScreen._psu_transaction.__get__(screen)
    return screen


class PSUSafetyCorrectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_voltage_monitor_transaction_blocks_channel_change_until_both_queries_finish(self):
        lock = threading.Lock()
        selected = {"channel": None}
        events = []
        first_query_entered = threading.Event()
        release_query = threading.Event()
        instrument = MagicMock()

        def write(command):
            events.append(command)
            if command.startswith("INST:NSEL "):
                selected["channel"] = int(command.rsplit(" ", 1)[1])

        def query(command):
            events.append(command)
            if command == "MEAS:VOLT?":
                first_query_entered.set()
                release_query.wait(timeout=2)
                return "28.0"
            if command == "MEAS:CURR?":
                return "1.0"
            return "0"

        instrument.write.side_effect = write
        instrument.query.side_effect = query
        owner = SimpleNamespace(psu_inst=instrument, psu_lock=lock)
        screen = SimpleNamespace(psu_owner=owner, psu_lock=lock, psu_inst=instrument)
        screen._psu_transaction = full_test_screen.FullTestScreen._psu_transaction.__get__(screen)
        stopped = threading.Event()
        monitor = VoltageMonitorThread(
            lambda *_args, **_kwargs: "", stopped, channel=1,
            psu_transaction=screen._psu_transaction,
        )
        monitor.start()
        self.assertTrue(first_query_entered.wait(1))

        competitor_done = threading.Event()

        def select_channel_two():
            with lock:
                instrument.write("INST:NSEL 2")
            competitor_done.set()

        competitor = threading.Thread(target=select_channel_two)
        competitor.start()
        time.sleep(0.03)
        self.assertFalse(competitor_done.is_set())
        self.assertNotIn("INST:NSEL 2", events)

        release_query.set()
        self.assertTrue(competitor_done.wait(1))
        stopped.set()
        monitor.stop()
        monitor.wait(1000)
        competitor.join(timeout=1)
        self.assertEqual(events[:4], ["INST:NSEL 1", "MEAS:VOLT?", "MEAS:CURR?", "INST:NSEL 2"])

    def test_transaction_reads_published_session_only_after_shared_lock_acquisition(self):
        lock = threading.Lock()
        lock_entered = threading.Event()
        owner = SimpleNamespace(psu_inst=None, psu_lock=lock)

        class ObservedLock:
            def __enter__(self):
                lock.acquire()
                lock_entered.set()
                return self
            def __exit__(self, *_args):
                lock.release()

        # Property access asserts that run_psu_transaction has acquired the lock.
        class Owner:
            psu_lock = ObservedLock()
            @property
            def psu_inst(self):
                self_read_under_lock["ok"] = lock_entered.is_set()
                return current["handle"]

        current = {"handle": object()}
        self_read_under_lock = {"ok": False}
        owner = Owner()
        result = run_psu_transaction(owner, None, None, lambda inst: inst)
        self.assertIs(result, current["handle"])
        self.assertTrue(self_read_under_lock["ok"])

    def test_session_replacement_waits_until_active_transaction_releases_lock(self):
        lock = threading.RLock()
        old, replacement = MagicMock(), MagicMock()
        owner = SimpleNamespace(psu_inst=old, psu_lock=lock)
        entered = threading.Event()
        release = threading.Event()
        publish_attempted = threading.Event()
        published = threading.Event()
        observed = []

        def operation(inst):
            observed.append(inst)
            entered.set()
            self.assertTrue(release.wait(2))
            inst.write("transaction complete")

        transaction = threading.Thread(
            target=lambda: run_psu_transaction(owner, None, None, operation)
        )
        transaction.start()
        self.assertTrue(entered.wait(1))

        def replace():
            publish_attempted.set()
            with owner.psu_lock:
                owner.psu_inst = replacement
                old.close()
            published.set()

        publisher = threading.Thread(target=replace)
        publisher.start()
        self.assertTrue(publish_attempted.wait(1))
        self.assertFalse(published.is_set())
        old.close.assert_not_called()
        release.set()
        transaction.join(1)
        publisher.join(1)
        self.assertFalse(transaction.is_alive())
        self.assertFalse(publisher.is_alive())
        self.assertEqual(observed, [old])
        old.write.assert_called_once_with("transaction complete")
        old.close.assert_called_once_with()

    def test_single_test_shutdown_keeps_one_session_during_replacement(self):
        lock = threading.RLock()
        old, replacement = MagicMock(), MagicMock()
        old.query.return_value = "OFF"
        owner = SimpleNamespace(psu_inst=old, psu_lock=lock)
        screen = SimpleNamespace(
            psu_owner=owner, psu_inst=old, psu_lock=lock,
            _psu_shutdown_lock=threading.Lock(),
        )
        screen._psu_transaction = single_test_interface.SingleTestScreen._psu_transaction.__get__(screen)
        entered_first_command = threading.Event()
        release_transaction = threading.Event()
        replacement_attempted = threading.Event()
        replaced = threading.Event()
        def write(command):
            if command == "*CLS":
                entered_first_command.set()
                self.assertTrue(release_transaction.wait(2))

        old.write.side_effect = write
        outcome = []
        with unittest.mock.patch("screens.single_test_interface.time.sleep"):
            shutdown = threading.Thread(
                target=lambda: outcome.append(
                    single_test_interface.SingleTestScreen._safe_shutdown_all_psu_channels(
                        screen, "replacement race",
                    )
                )
            )
            shutdown.start()
            self.assertTrue(entered_first_command.wait(1))

            def publish_replacement():
                replacement_attempted.set()
                with owner.psu_lock:
                    owner.psu_inst = replacement
                    old.close()
                replaced.set()

            publisher = threading.Thread(target=publish_replacement)
            publisher.start()
            self.assertTrue(replacement_attempted.wait(1))
            self.assertFalse(replaced.is_set())
            old.close.assert_not_called()
            release_transaction.set()
            shutdown.join(2)
            publisher.join(2)

        self.assertFalse(shutdown.is_alive())
        self.assertFalse(publisher.is_alive())
        self.assertEqual(outcome, [True])
        self.assertEqual(old.query.call_count, 3)
        self.assertEqual(
            [call.args[0] for call in old.write.call_args_list],
            ["*CLS", "INST:NSEL 1", "OUTP OFF", "INST:NSEL 2", "OUTP OFF",
             "INST:NSEL 3", "OUTP OFF"],
        )
        replacement.write.assert_not_called()
        old.close.assert_called_once_with()

    def test_abort_shutdown_uses_owner_session_for_atomic_ch1_ch2_cleanup(self):
        for screen_module, screen_class in (
            (single_test_interface, single_test_interface.SingleTestScreen),
            (full_test_screen, full_test_screen.FullTestScreen),
        ):
            with self.subTest(screen=screen_class.__name__):
                lock = threading.RLock()
                stale, current = MagicMock(), MagicMock()
                current.query.return_value = "OFF"
                owner = SimpleNamespace(psu_inst=current, psu_lock=lock)
                screen = SimpleNamespace(
                    psu_owner=owner, psu_inst=stale, psu_lock=lock,
                    log_signal=SimpleNamespace(emit=MagicMock()),
                )
                screen._psu_transaction = screen_class._psu_transaction.__get__(screen)
                with unittest.mock.patch(f"screens.{screen_module.__name__.split('.')[-1]}.time.sleep"):
                    ok = screen_class._abort_shutdown_psu_ch1_ch2(screen, "test abort")
                self.assertTrue(ok)
                stale.write.assert_not_called()
                self.assertEqual(
                    [call.args[0] for call in current.write.call_args_list],
                    [":OUTP CH1,OFF", "SOUR1:CURR:PROT:STAT OFF",
                     ":OUTP CH2,OFF", "SOUR2:CURR:PROT:STAT OFF"],
                )
                self.assertEqual(
                    [call.args[0] for call in current.query.call_args_list],
                    [":OUTP? CH1", ":OUTP? CH2"],
                )

    def test_abort_cleanup_mode_sends_off_without_readback_and_records_write_failures(self):
        for screen_module, screen_class in (
            (single_test_interface, single_test_interface.SingleTestScreen),
            (full_test_screen, full_test_screen.FullTestScreen),
        ):
            with self.subTest(screen=screen_class.__name__):
                lock = threading.RLock()
                current = MagicMock()
                def write(command):
                    if command == ":OUTP CH1,OFF":
                        raise OSError("CH1 OFF write failed")

                current.write.side_effect = write
                owner = SimpleNamespace(psu_inst=current, psu_lock=lock)
                screen = SimpleNamespace(
                    psu_owner=owner, psu_inst=current, psu_lock=lock,
                    log_signal=SimpleNamespace(emit=MagicMock()),
                )
                screen._psu_transaction = screen_class._psu_transaction.__get__(screen)
                with unittest.mock.patch(f"screens.{screen_module.__name__.split('.')[-1]}.time.sleep"):
                    ok = screen_class._abort_shutdown_psu_ch1_ch2(
                        screen, "confirmed abort", command_off=True, verify_output=False,
                    )
                self.assertFalse(ok)
                self.assertEqual(screen._abort_psu_off_results, {1: False, 2: True})
                current.query.assert_not_called()
                self.assertEqual(
                    [call.args[0] for call in current.write.call_args_list],
                    [":OUTP CH1,OFF", ":OUTP CH2,OFF"],
                )
                self.assertTrue(any("CH1 OFF command failed" in call.args[0]
                                    for call in screen.log_signal.emit.call_args_list))

    def test_active_helpers_resolve_owner_session_after_lock_acquisition(self):
        for helper_name, helper in (
            ("ensure_off", lambda owner: ensure_psu_channel_off(owner, 1)),
            ("turn_on", lambda owner: turn_on_psu_channel(owner, 1, 28.0, 1.0)),
        ):
            with self.subTest(helper=helper_name):
                base_lock = threading.Lock()
                attempted = threading.Event()
                old, current = MagicMock(), MagicMock()
                current.query.side_effect = ["ON", "OFF"] if helper_name == "ensure_off" else None
                if helper_name != "ensure_off":
                    current.query.return_value = "ON"

                class ObservedLock:
                    def __enter__(self):
                        attempted.set()
                        base_lock.acquire()
                        return self
                    def __exit__(self, *_args):
                        base_lock.release()

                owner = SimpleNamespace(psu_inst=old, psu_lock=ObservedLock())
                result = []
                with unittest.mock.patch("psu.psu_helpers.time.sleep"):
                    base_lock.acquire()
                    worker = threading.Thread(target=lambda: result.append(helper(owner)))
                    worker.start()
                    self.assertTrue(attempted.wait(1))
                    owner.psu_inst = current
                    base_lock.release()
                    worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertEqual(result, [True])
                old.write.assert_not_called()
                old.query.assert_not_called()
                current.write.assert_called()
                if helper_name == "ensure_off":
                    current.write.assert_called_once_with("OUTP CH1,OFF")
                    self.assertEqual(current.query.call_args_list, [
                        unittest.mock.call("OUTP? CH1"),
                        unittest.mock.call("OUTP? CH1"),
                    ])
                else:
                    current.query.assert_called_once_with(":OUTP? CH1")

    def test_self_check_status_refresh_leaves_ch3_off(self):
        lock = threading.RLock()
        active, stale = MagicMock(), MagicMock()
        active.query.return_value = "OFF"
        owner = SimpleNamespace(
            psu_inst=active, psu_lock=lock,
            device_status={"Microcontroller": False},
        )
        monitor = SimpleNamespace(
            _psu_lock=lock, _listeners=[],
            refresh_for_self_test=lambda _worker: None,
            _remove_dead_listener=MagicMock(),
            _open_stm32_serial=lambda: None,
        )
        thread = main3._SelfTestRefreshThread(monitor, owner)
        with unittest.mock.patch.object(main3.time, "sleep"):
            thread.run()
        active.query.assert_called_once_with(":OUTP? CH3")
        active.write.assert_not_called()
        self.assertFalse(owner.device_status["Microcontroller"])
        stale.write.assert_not_called()
        stale.query.assert_not_called()

    def test_monitor_istj_reconnect_does_not_query_or_toggle_psu_ch3(self):
        lock = threading.RLock()
        instrument = MagicMock()
        instrument.query.side_effect = ["OFF", "ON"]
        monitor = DeviceMonitor()
        monitor._worker = SimpleNamespace(psu_inst=instrument)
        monitor._psu_lock = lock
        monitor._open_stm32_serial = lambda: None

        self.assertFalse(monitor._try_reconnect_stm32(force_power_on=True))
        instrument.query.assert_not_called()
        instrument.write.assert_not_called()

    def test_monitor_istj_reconnect_does_not_query_ch3_when_already_on(self):
        lock = threading.RLock()
        instrument = MagicMock()
        instrument.query.return_value = "ON"
        monitor = DeviceMonitor()
        monitor._worker = SimpleNamespace(psu_inst=instrument)
        monitor._psu_lock = lock
        monitor._open_stm32_serial = lambda: None

        with unittest.mock.patch.object(time, "sleep"):
            self.assertFalse(monitor._try_reconnect_stm32())

        instrument.write.assert_not_called()
        instrument.query.assert_not_called()

    def test_device_listeners_resolve_replaced_session_from_owner(self):
        lock = threading.RLock()
        stale, current = MagicMock(), MagicMock()
        current.query.side_effect = ["RIGOL TECHNOLOGIES,DP832,MOCK,1.0", "ON"]
        owner = SimpleNamespace(psu_inst=current, psu_lock=lock)
        listener = PSUListener(stale, lock, psu_owner=owner)
        poll_count = {"value": 0}

        def stop_after_one_poll(_milliseconds):
            poll_count["value"] += 1
            if poll_count["value"] == 2:
                listener.stop()

        listener.msleep = stop_after_one_poll
        listener.run()
        self.assertIs(listener.psu_inst, current)
        current.query.assert_called_once_with("*IDN?")
        stale.query.assert_not_called()

        mcu_listener = STM32Listener(
            object(), psu_inst=stale, psu_lock=lock, psu_owner=owner,
        )
        self.assertTrue(mcu_listener._psu_ch3_is_on())
        self.assertIs(mcu_listener.psu_inst, current)
        self.assertEqual(current.query.call_args_list[-1], unittest.mock.call(":OUTP? CH3"))
        stale.query.assert_not_called()

    def test_full_shutdown_resolves_one_owner_session_for_all_channels(self):
        instrument = MagicMock()
        instrument.query.side_effect = ["OFF", "OFF", "OFF"]
        lock = threading.RLock()
        owner = SimpleNamespace(psu_inst=instrument, psu_lock=lock, resource_managers={})
        screen = SimpleNamespace(
            psu_owner=owner, psu_inst=None, psu_lock=lock,
            _psu_shutdown_lock=threading.Lock(), rm=object(),
        )
        screen._psu_transaction = full_test_screen.FullTestScreen._psu_transaction.__get__(screen)
        result = full_test_screen.FullTestScreen._safe_shutdown_all_psu_channels(screen, "owner")
        self.assertTrue(result.success)
        self.assertEqual(instrument.write.call_args_list[1:], [
            unittest.mock.call("OUTP CH1,OFF"),
            unittest.mock.call("OUTP CH2,OFF"),
            unittest.mock.call("OUTP CH3,OFF"),
        ])
        self.assertEqual(instrument.query.call_args_list, [
            unittest.mock.call("OUTP? CH1"),
            unittest.mock.call("OUTP? CH2"),
            unittest.mock.call("OUTP? CH3"),
        ])

    def test_invalid_new_test_configuration_does_not_clear_ch3_abort_block(self):
        for screen_type in (full_test_screen.FullTestScreen, single_test_interface.SingleTestScreen):
            with self.subTest(screen=screen_type.__name__):
                monitor = SimpleNamespace(allow_ch3_recovery_after_new_test=MagicMock())
                previous_monitor = getattr(self.app, "_active_monitor", None)
                self.app._active_monitor = monitor
                screen = SimpleNamespace(
                    test_running=False, config_locked=False,
                    show_validation_error=MagicMock(),
                )
                screen_type.start_test(screen)
                monitor.allow_ch3_recovery_after_new_test.assert_not_called()
                self.app._active_monitor = previous_monitor

    def test_initialization_failure_does_not_use_application_monitor(self):
        for module, screen_type in (
            (full_test_screen, full_test_screen.FullTestScreen),
            (single_test_interface, single_test_interface.SingleTestScreen),
        ):
            with self.subTest(screen=screen_type.__name__):
                monitor = SimpleNamespace(block_ch3_recovery_until_new_test=MagicMock())
                previous_monitor = getattr(self.app, "_active_monitor", None)
                self.app._active_monitor = monitor
                screen = SimpleNamespace(
                    abort_event=threading.Event(), _exit_pending=False,
                    test_running=True, _test_lifecycle_active=True,
                    _abort_request_in_progress=False, start_btn=MagicMock(),
                    abort_btn=MagicMock(), back_btn=MagicMock(), lock_btn=MagicMock(),
                    log_signal=SimpleNamespace(emit=MagicMock()),
                    _queue_popup=MagicMock(),
                    _release_startup_monitor=MagicMock(),
                )
                with unittest.mock.patch.object(module, "_worker_diagnostic"), \
                     unittest.mock.patch.object(module, "remove_apx_recovery_hooks"), \
                     unittest.mock.patch.object(module, "remove_relay_hooks"), \
                     unittest.mock.patch.object(module, "remove_tuning_hooks"):
                    screen_type._on_initialization_failed(screen, "mock startup error")
                monitor.block_ch3_recovery_until_new_test.assert_not_called()
                self.assertFalse(screen._test_lifecycle_active)
                self.app._active_monitor = previous_monitor

    def test_current_measurement_requires_transaction_and_blocks_channel_interleaving(self):
        for channel, measure in ((1, check_current_ch1), (3, check_current_ch3)):
            with self.subTest(channel=channel):
                lock = threading.Lock()
                selected = []
                entered = threading.Event()
                release = threading.Event()
                inst = MagicMock()

                def write(command):
                    selected.append(command)

                def query(command):
                    selected.append(command)
                    entered.set()
                    self.assertTrue(release.wait(2))
                    return "1.5"

                inst.write.side_effect = write
                inst.query.side_effect = query
                owner = SimpleNamespace(psu_inst=inst, psu_lock=lock)
                def read_current():
                    if channel == 1:
                        return measure(
                            inst,
                            transaction=lambda operation: run_psu_transaction(
                                owner, None, None, operation,
                            ),
                        )
                    return measure(owner=owner)

                measured = []
                reader = threading.Thread(target=lambda: measured.append(read_current()))
                reader.start()
                self.assertTrue(entered.wait(1))
                competitor_done = threading.Event()
                competitor_attempted = threading.Event()

                def select_ch2():
                    competitor_attempted.set()
                    run_psu_transaction(owner, None, None, lambda active: active.write("INST:NSEL 2"))
                    competitor_done.set()

                competitor = threading.Thread(target=select_ch2)
                competitor.start()
                self.assertTrue(competitor_attempted.wait(1))
                # The transaction remains blocked by the held shared lock;
                # completion is checked after an event barrier, not a sleep.
                self.assertFalse(competitor_done.is_set())
                release.set()
                reader.join(1)
                competitor.join(1)
                self.assertFalse(reader.is_alive())
                self.assertFalse(competitor.is_alive())
                if channel == 3:
                    self.assertEqual(selected, [":MEAS:CURR? CH3", "INST:NSEL 2"])
                else:
                    self.assertEqual(selected, [f"INST:NSEL {channel}", "MEAS:CURR?", "INST:NSEL 2"])
                self.assertEqual(measured[0]["result"], "PASS")

    def test_current_measurement_without_shared_context_fails_without_io(self):
        inst = MagicMock()
        for measure in (check_current_ch1, check_current_ch3):
            result = measure(inst)
            self.assertEqual(result["result"], "FAIL")
            self.assertIsNone(result["value"])
        inst.write.assert_not_called()
        inst.query.assert_not_called()

    def test_ch1_current_log_includes_limits_for_pass_and_fail(self):
        passing = check_current_ch1(
            object(), transaction=lambda _operation: 1.5,
        )
        failing = check_current_ch1(
            object(), transaction=lambda _operation: 1.0,
        )

        self.assertEqual(passing["result"], "PASS")
        self.assertIn("[1.30–2.00 A]", passing["observation"])
        self.assertEqual(failing["result"], "FAIL")
        self.assertIn("[1.30–2.00 A]", failing["observation"])
        self.assertNotIn("Limits:", passing["observation"])
        self.assertNotIn("Limits:", failing["observation"])

    def test_voltage_monitor_rejects_missing_transaction_callback(self):
        with self.assertRaisesRegex(ValueError, "shared PSU transaction"):
            VoltageMonitorThread(lambda *_a, **_k: "", threading.Event())

    def test_abort_worker_timeout_defers_cleanup_then_auto_resumes_after_worker_stops(self):
        for module, screen_type in (
            (full_test_screen, full_test_screen.FullTestScreen),
            (single_test_interface, single_test_interface.SingleTestScreen),
        ):
            with self.subTest(module=module.__name__):
                running = {"value": True}
                worker = SimpleNamespace(
                    isRunning=lambda: running["value"],
                    wait=MagicMock(return_value=False),
                )
                cleanup = MagicMock()
                screen = SimpleNamespace(
                    _abort_request_in_progress=True,
                    init_thread=worker, psu_thread=None,
                    stop_voltage_monitoring=cleanup,
                    device_listeners=[], _reconnect_lock=threading.Lock(),
                )
                first = module.AbortWaitThread(screen)
                first.run()
                self.assertFalse(first.result[0])
                cleanup.assert_not_called()

                running["value"] = False
                retry = module.AbortWaitThread(screen)
                retry.run()
                self.assertEqual(retry.result, (True, ""))
                cleanup.assert_called_once_with(wait_for_exit=True)
                screen._abort_wait_timed_out = True
                screen._abort_request_in_progress = True
                screen._exit_waiting_for_abort = False
                screen._exit_waiting_for_completion = False
                screen._connect_abort_worker_completion_signals = MagicMock()
                screen._abort_coordination_workers_stopped = MagicMock(return_value=True)
                screen._launch_abort_wait_coordinator = MagicMock()
                screen_type._on_abort_active_worker_finished(screen)
                screen._launch_abort_wait_coordinator.assert_called_once_with()

    def test_disconnect_reconnect_lock_timeout_prevents_channel_shutdown(self):
        class BusyLock:
            def acquire(self, timeout):
                return False
            def release(self):
                raise AssertionError("a lock that was not acquired must not be released")

        for module in (full_test_screen, single_test_interface):
            with self.subTest(module=module.__name__):
                shutdown = MagicMock(return_value=True)
                screen = SimpleNamespace(
                    _completion_cleanup_thread=None,
                    init_thread=None, psu_thread=None,
                    stop_voltage_monitoring=MagicMock(),
                    device_listeners=[], _reconnect_lock=BusyLock(),
                    _safe_shutdown_all_psu_channels=shutdown,
                )
                worker = module.DisconnectCleanupThread(screen, all_channels=True)
                results = []
                worker.finished_result.connect(lambda ok, error: results.append((ok, error)))
                worker.run()
                shutdown.assert_not_called()
                self.assertEqual(len(results), 1)
                self.assertFalse(results[0][0])

    def test_reconnect_lock_timeout_prevents_session_retirement(self):
        class BusyLock:
            def __init__(self):
                self.release_called = False
            def acquire(self, timeout):
                self.timeout = timeout
                return False
            def release(self):
                self.release_called = True

        lock = BusyLock()
        with self.assertRaisesRegex(TimeoutError, "PSU reconnect"):
            acquire_reconnect_lock(lock, "PSU reconnect")
        self.assertFalse(lock.release_called)

    def test_abort_monitor_pause_blocks_ch3_restore_until_next_test(self):
        monitor = DeviceMonitor()
        monitor._invoke_timer_owner = lambda _slot: setattr(monitor, "_self_test_resume_timer", True) or True
        monitor.publish_worker_sessions = lambda: None
        resumed = []
        monitor.resume_after_self_test = lambda: resumed.append(True)

        monitor.request_abort_cleanup_hold()
        self.assertFalse(monitor._try_reconnect_stm32(force_power_on=True))
        self.assertTrue(monitor.pause_for_abort_cleanup())
        self.assertTrue(monitor._abort_cleanup_pause_active)
        self.assertTrue(monitor._abort_ch3_restore_block)
        monitor._disconnected_devices.update({"Microcontroller", "PSU (Power Supply)"})
        monitor._try_reconnect_psu = MagicMock(return_value=True)
        monitor._try_reconnect_stm32 = MagicMock(return_value=True)
        monitor._poll_reconnect()
        monitor._try_reconnect_psu.assert_not_called()
        monitor._try_reconnect_stm32.assert_not_called()
        monitor._try_reconnect_stm32 = DeviceMonitor._try_reconnect_stm32.__get__(monitor)
        self.assertFalse(monitor._try_reconnect_stm32(force_power_on=True))
        monitor.resume_after_abort_cleanup()
        self.assertEqual(resumed, [True])
        self.assertFalse(monitor._abort_cleanup_pause_active)
        self.assertTrue(monitor._abort_ch3_restore_block)
        monitor.allow_ch3_recovery_after_new_test()
        self.assertFalse(monitor._abort_ch3_restore_block)

    def test_device_monitor_direct_recovery_is_blocked_during_shutdown(self):
        monitor = DeviceMonitor()
        monitor._shutdown_in_progress = True
        monitor._worker = SimpleNamespace(psu_inst=MagicMock())

        self.assertFalse(monitor._try_reconnect_stm32(force_power_on=True))
        monitor._worker.psu_inst.write.assert_not_called()

    def test_abort_completion_callback_does_not_use_application_monitor(self):
        for module, screen_type in (
            (full_test_screen, full_test_screen.FullTestScreen),
            (single_test_interface, single_test_interface.SingleTestScreen),
        ):
            with self.subTest(screen=screen_type.__name__):
                import inspect
                callback_source = inspect.getsource(screen_type._on_abort_finished)
                self.assertNotIn("_active_monitor", callback_source)
                self.assertNotIn("resume_after_abort_cleanup", callback_source)

    def test_close_path_does_not_pause_application_monitor_from_test_screen(self):
        order = []
        monitor = SimpleNamespace(
            pause_for_abort_cleanup=lambda: order.append("paused") or True,
        )
        previous = getattr(self.app, "_active_monitor", None)
        self.app._active_monitor = monitor
        screen = SimpleNamespace(
            _abort_request_in_progress=True, _exit_pending=True,
            init_thread=None, psu_thread=None,
            stop_voltage_monitoring=lambda wait_for_exit=False: None,
            device_listeners=[], _reconnect_lock=threading.Lock(),
        )
        thread = full_test_screen.AbortWaitThread(screen)
        thread.run()
        self.assertEqual(thread.result, (True, ""))
        self.assertEqual(order, [])
        self.assertFalse(hasattr(screen, "_abort_device_monitor"))
        self.app._active_monitor = previous

    def test_full_shutdown_requires_off_readback_for_each_channel(self):
        instrument = MagicMock()
        instrument.query.side_effect = ["OFF", "0", "OFF"]
        screen = _screen_for_full_shutdown(instrument)
        result = full_test_screen.FullTestScreen._safe_shutdown_all_psu_channels(screen, "test")
        self.assertTrue(result.success)
        self.assertEqual(list(result.channels), [1, 2, 3])
        self.assertEqual(
            [call.args[0] for call in instrument.write.call_args_list],
            ["*CLS", "OUTP CH1,OFF", "OUTP CH2,OFF", "OUTP CH3,OFF"],
        )
        self.assertEqual(
            [call.args[0] for call in instrument.query.call_args_list],
            ["OUTP? CH1", "OUTP? CH2", "OUTP? CH3"],
        )

    def test_full_shutdown_reports_invalid_readback_and_partial_channel_failure(self):
        instrument = MagicMock()
        instrument.query.side_effect = ["OFF", "ON", RuntimeError("read timeout")]
        screen = _screen_for_full_shutdown(instrument)
        result = full_test_screen.FullTestScreen._safe_shutdown_all_psu_channels(screen, "test")
        self.assertFalse(result.success)
        self.assertTrue(result.channels[1]["verified_off"])
        self.assertFalse(result.channels[2]["verified_off"])
        self.assertFalse(result.channels[3]["verified_off"])
        self.assertTrue(result.channels[3]["write_succeeded"])
        self.assertIsNone(result.channels[3]["readback"])
        self.assertIn("CH2", result.diagnostic)
        self.assertIn("CH3", result.diagnostic)
        self.assertEqual(instrument.write.call_count, 4)  # CLS plus all three OFF writes

    def test_full_shutdown_distinguishes_off_write_failure_from_readback_failure(self):
        instrument = MagicMock()
        instrument.write.side_effect = [None, None, RuntimeError("write failed"), None]
        instrument.query.side_effect = ["OFF", "OFF"]
        screen = _screen_for_full_shutdown(instrument)
        result = full_test_screen.FullTestScreen._safe_shutdown_all_psu_channels(screen, "test")
        self.assertFalse(result.success)
        self.assertTrue(result.channels[1]["write_succeeded"])
        self.assertTrue(result.channels[1]["verified_off"])
        self.assertFalse(result.channels[2]["write_succeeded"])
        self.assertFalse(result.channels[2]["verified_off"])
        self.assertTrue(result.channels[3]["write_succeeded"])

    def test_full_and_single_abort_wait_do_not_access_application_monitor(self):
        for module in (full_test_screen, single_test_interface):
            with self.subTest(module=module.__name__):
                order = []
                monitor = SimpleNamespace(
                    pause_for_abort_cleanup=lambda: order.append("pause") or True,
                )
                previous = getattr(self.app, "_active_monitor", None)
                self.app._active_monitor = monitor
                screen = SimpleNamespace(
                    _abort_request_in_progress=True,
                    init_thread=None, psu_thread=None,
                    stop_voltage_monitoring=lambda wait_for_exit=False: order.append("stop monitor"),
                    device_listeners=[], _reconnect_lock=threading.Lock(),
                )
                thread = module.AbortWaitThread(screen)
                thread.run()
                self.assertEqual(thread.result, (True, ""))
                self.assertEqual(order, ["stop monitor"])
                self.assertFalse(hasattr(screen, "_abort_device_monitor"))
                self.app._active_monitor = previous


if __name__ == "__main__":
    unittest.main()
