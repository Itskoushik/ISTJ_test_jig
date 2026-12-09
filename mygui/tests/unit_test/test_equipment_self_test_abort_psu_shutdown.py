"""Equipment Self Test abort uses explicit, verified CH1/CH2 shutdown."""

import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from devices import apx_analyzer
from screens.equipment_self_check_screen import SelfTestWorker
from psu.psu_automation import PSUAutomation


class _TrackingLock:
    def __init__(self):
        self.held = False

    def __enter__(self):
        self.held = True
        return self

    def __exit__(self, *_exc):
        self.held = False


class EquipmentSelfTestAbortPsuShutdownTests(unittest.TestCase):
    def _worker(self, responses=("OFF", "OFF"), events=None):
        worker = SelfTestWorker("All Devices", True, [], [], monitor=None)
        events = events if events is not None else []
        lock = _TrackingLock()
        responses = iter(responses)

        class Instrument:
            def write(self, command):
                self_owner = worker.psu.psu_inst
                self.assert_locked(self_owner, lock)
                events.append(("write", command))

            def query(self, command):
                self_owner = worker.psu.psu_inst
                self.assert_locked(self_owner, lock)
                events.append(("query", command))
                response = next(responses)
                if isinstance(response, Exception):
                    raise response
                return response

            @staticmethod
            def assert_locked(_owner, shared_lock):
                if not shared_lock.held:
                    raise AssertionError("PSU transaction did not hold the shared lock")

        worker.psu.psu_lock = lock
        worker.psu.psu_inst = Instrument()
        worker._test_events = events
        return worker, events

    def test_configure_channel_arms_current_plus_margin_before_output(self):
        host = SimpleNamespace(is_aborted=lambda: False)
        for channel, voltage, current in ((1, 28.0, 2.6), (2, 12.0, 2.0), (3, 5.0, 1.0)):
            with self.subTest(channel=channel):
                automation = PSUAutomation(host)
                automation.psu_inst = object()
                commands = []
                def record_command(command):
                    commands.append(command)
                    return "ON" if "?" in command else ""
                automation.psu_send_command = record_command

                self.assertTrue(automation.configure_channel(channel, voltage, current))

                limit = round(current + 0.2, 3)
                threshold = f"SOUR{channel}:CURR:PROT {limit}"
                protection_on = f"SOUR{channel}:CURR:PROT:STAT ON"
                output_on = f":OUTP CH{channel},ON"
                self.assertLess(commands.index(threshold), commands.index(protection_on))
                self.assertLess(commands.index(protection_on), commands.index(output_on))


    def test_abort_sends_scoped_off_and_readback_pairs_in_order(self):
        worker, events = self._worker()
        messages = []
        worker.log_signal.connect(lambda message, error: messages.append((message, error)))

        terminal = StringIO()
        with redirect_stdout(terminal):
            self.assertTrue(worker._shutdown_psu_ch1_ch2_for_abort())

        self.assertEqual(events, [
            ("write", ":OUTP CH1,OFF"),
            ("query", ":OUTP? CH1"),
            ("write", ":OUTP CH2,OFF"),
            ("query", ":OUTP? CH2"),
        ])
        self.assertEqual(worker._abort_psu_off_results, {1: True, 2: True})
        self.assertFalse(any("CH3" in command.upper() for _kind, command in events))
        self.assertFalse(any(command.strip().upper() == "OUTP OFF" for _kind, command in events))
        self.assertIn("[CLEANUP] PSU CH1 forced OFF and verified.", terminal.getvalue())
        self.assertIn("[CLEANUP] PSU CH2 forced OFF and verified.", terminal.getvalue())
        self.assertFalse(any("forced OFF and verified" in message for message, _ in messages))

    def test_failed_readback_is_not_reported_as_verified_off(self):
        worker, events = self._worker(responses=("OFF", "ON"))
        messages = []
        worker.log_signal.connect(lambda message, error: messages.append((message, error)))

        self.assertFalse(worker._shutdown_psu_ch1_ch2_for_abort())

        self.assertEqual(worker._abort_psu_off_results, {1: True, 2: False})
        self.assertIn(("write", ":OUTP CH1,OFF"), events)
        self.assertIn(("query", ":OUTP? CH1"), events)
        self.assertIn(("write", ":OUTP CH2,OFF"), events)
        self.assertIn(("query", ":OUTP? CH2"), events)
        self.assertFalse(any("CH2 forced OFF and verified" in message for message, _ in messages))
        self.assertTrue(any("CH2 OFF could not be verified" in message and error
                            for message, error in messages))

    def test_ch2_shutdown_is_attempted_when_ch1_readback_fails(self):
        worker, events = self._worker(responses=("ON", "OFF"))

        self.assertFalse(worker._shutdown_psu_ch1_ch2_for_abort())

        self.assertEqual(events, [
            ("write", ":OUTP CH1,OFF"),
            ("query", ":OUTP? CH1"),
            ("write", ":OUTP CH2,OFF"),
            ("query", ":OUTP? CH2"),
        ])
        self.assertEqual(worker._abort_psu_off_results, {1: False, 2: True})

    def test_abort_shutdown_uses_monitor_published_session_and_shared_lock(self):
        worker, events = self._worker()
        active_handle = worker.psu.psu_inst
        stale_handle = MagicMock()
        worker.psu.psu_inst = stale_handle
        owner = SimpleNamespace(
            psu_inst=active_handle, psu_lock=worker.psu.psu_lock,
            psu_session_generation=3, psu_connection="USB::PSU",
            psu_identity="RIGOL,DP832,SN1,FW", resource_managers={"psu": object()},
        )
        worker._monitor = SimpleNamespace(_worker=owner, _psu_lock=worker.psu.psu_lock)

        self.assertTrue(worker._shutdown_psu_ch1_ch2_for_abort())

        self.assertIs(worker.psu.psu_inst, active_handle)
        self.assertEqual(events, [
            ("write", ":OUTP CH1,OFF"),
            ("query", ":OUTP? CH1"),
            ("write", ":OUTP CH2,OFF"),
            ("query", ":OUTP? CH2"),
        ])
        stale_handle.write.assert_not_called()
        stale_handle.query.assert_not_called()

    def test_abort_transport_failure_replaces_only_psu_and_retries_ch1_then_ch2(self):
        worker, events = self._worker()
        worker.abort_event.set()

        class BrokenInstrument:
            resource_name = "USB::PSU"

            def write(self, command):
                events.append(("old-write", command))
                raise OSError("VISA session is closed")

            def close(self):
                events.append(("old-close",))

        class Replacement:
            resource_name = "USB::PSU"

            def write(self, command):
                if not worker.psu.psu_lock.held:
                    raise AssertionError("replacement write ran outside PSU lock")
                events.append(("write", command))

            def query(self, command):
                if not worker.psu.psu_lock.held:
                    raise AssertionError("replacement query ran outside PSU lock")
                events.append(("query", command))
                return "OFF"

            def close(self):
                events.append(("replacement-close",))

        old_instrument = BrokenInstrument()
        replacement = Replacement()
        owner = SimpleNamespace(
            psu_inst=old_instrument, psu_lock=worker.psu.psu_lock,
            psu_session_generation=4, psu_connection="USB::PSU",
            psu_identity="RIGOL,DP832,SN1,FW", resource_managers={"psu": object()},
            device_status={"PSU (Power Supply)": True},
        )

        def publish(handle, _source, **metadata):
            if handle is not owner.psu_inst:
                owner.psu_session_generation += 1
            owner.psu_inst = handle
            owner.psu_session_valid = handle is not None
            owner.psu_connection = metadata.get("resource_name", owner.psu_connection)
            owner.psu_identity = metadata.get("identity", owner.psu_identity)
            if metadata.get("resource_manager") is not None:
                owner.resource_managers["psu"] = metadata["resource_manager"]

        owner.publish_psu_session = publish
        worker._monitor = SimpleNamespace(_worker=owner, _psu_lock=worker.psu.psu_lock)
        prior_apx = apx_analyzer.get_apx()
        apx_session = object()
        apx_analyzer.set_apx(apx_session)
        with patch("psu.psu_helpers.open_fresh_dp832_session",
                   return_value=(replacement, "USB::PSU", "RIGOL,DP832,SN1,FW")) as discover:
            try:
                self.assertTrue(worker._shutdown_psu_ch1_ch2_for_abort())
                self.assertIs(apx_analyzer.get_apx(), apx_session)
            finally:
                apx_analyzer.set_apx(prior_apx)

        discover.assert_called_once()
        self.assertTrue(discover.call_args.kwargs["lock_held"])
        self.assertIs(owner.psu_inst, replacement)
        self.assertIs(worker.psu.psu_inst, replacement)
        self.assertEqual(owner.psu_session_generation, 6)
        self.assertEqual(events, [
            ("old-write", ":OUTP CH1,OFF"), ("old-close",),
            ("write", ":OUTP CH1,OFF"), ("query", ":OUTP? CH1"),
            ("write", ":OUTP CH2,OFF"), ("query", ":OUTP? CH2"),
        ])
        self.assertFalse(any("CH3" in str(item).upper() for item in events))
        self.assertFalse(any("ON" in str(item).upper() for item in events))

    def test_ch2_transport_failure_recovery_restarts_shutdown_at_ch1(self):
        worker, events = self._worker()
        class BrokenOnCh2:
            resource_name = "USB::PSU"
            def write(self, command):
                events.append(("old-write", command))
                if command.endswith("CH2,OFF"):
                    raise OSError("VISA timeout")
            def query(self, command):
                events.append(("old-query", command))
                return "OFF"
            def close(self):
                events.append(("old-close",))

        class Replacement:
            def write(self, command):
                events.append(("new-write", command))
            def query(self, command):
                events.append(("new-query", command))
                return "OFF"

        owner = SimpleNamespace(
            psu_inst=BrokenOnCh2(), psu_lock=worker.psu.psu_lock,
            psu_session_generation=9, psu_connection="USB::PSU",
            psu_identity="RIGOL,DP832,SN1,FW", resource_managers={"psu": object()},
        )
        def publish(handle, _source, **metadata):
            if handle is not owner.psu_inst:
                owner.psu_session_generation += 1
            owner.psu_inst = handle
            owner.psu_connection = metadata.get("resource_name", owner.psu_connection)
            owner.psu_identity = metadata.get("identity", owner.psu_identity)
        owner.publish_psu_session = publish
        worker._monitor = SimpleNamespace(_worker=owner, _psu_lock=worker.psu.psu_lock)
        with patch("psu.psu_helpers.open_fresh_dp832_session",
                   return_value=(Replacement(), "USB::PSU", "RIGOL,DP832,SN1,FW")):
            self.assertTrue(worker._shutdown_psu_ch1_ch2_for_abort())
        self.assertEqual(
            [event for event in events if event[0] == "new-write"],
            [("new-write", ":OUTP CH1,OFF"), ("new-write", ":OUTP CH2,OFF")],
        )

    def test_abort_cleanup_runs_targeted_psu_shutdown_before_apx_shutdown(self):
        events = []
        worker, events = self._worker(events=events)
        worker.abort_event.set()
        worker._resume_monitor_listeners = lambda: events.append(("resume", "listeners"))

        class Generator:
            @property
            def On(self):
                return True

            @On.setter
            def On(self, value):
                if value is False:
                    events.append(("apx", "generator-off"))

        class AudibleMonitor:
            @property
            def Enabled(self):
                return True

            @Enabled.setter
            def Enabled(self, value):
                if value is False:
                    events.append(("apx", "audible-monitor-off"))

        apx = type("APX", (), {
            "Version": type("Version", (), {"SoftwareVersion": "test"})(),
            "IsDemoMode": False,
            "BenchMode": type("BenchMode", (), {"Generator": Generator()})(),
            "AudibleSignalMonitor": AudibleMonitor(),
        })()

        previous = apx_analyzer.get_apx()
        apx_analyzer.set_apx(apx)
        try:
            worker._cleanup_after_test()
        finally:
            apx_analyzer.set_apx(previous)

        ch1_write = events.index(("write", ":OUTP CH1,OFF"))
        ch1_read = events.index(("query", ":OUTP? CH1"))
        ch2_write = events.index(("write", ":OUTP CH2,OFF"))
        ch2_read = events.index(("query", ":OUTP? CH2"))
        apx_off = events.index(("apx", "generator-off"))
        self.assertLess(ch1_write, ch1_read)
        self.assertLess(ch1_read, ch2_write)
        self.assertLess(ch2_write, ch2_read)
        self.assertLess(ch2_read, apx_off)
        self.assertNotIn(("resume", "listeners"), events)
        self.assertFalse(any("CH3" in command.upper()
                             for kind, command in events if kind in ("write", "query")))
        self.assertFalse(any(command.strip().upper() == "OUTP OFF" for kind, command in events if kind == "write"))

    def test_normal_cleanup_runs_targeted_shutdown_and_reports_failure(self):
        worker, events = self._worker(responses=("OFF", "OFF"))

        with patch("devices.apx_analyzer.get_apx", return_value=None):
            worker._cleanup_after_test()

        self.assertEqual(events, [
            ("write", ":OUTP CH1,OFF"),
            ("query", ":OUTP? CH1"),
            ("write", ":OUTP CH2,OFF"),
            ("query", ":OUTP? CH2"),
        ])
        self.assertTrue(worker._passed)
        self.assertFalse(any("CH3" in command.upper() for _kind, command in events))
        self.assertFalse(any(command.strip().upper() == "OUTP OFF"
                             for _kind, command in events))

        failed, failed_events = self._worker(responses=("ON", "OFF"))
        with patch("devices.apx_analyzer.get_apx", return_value=None):
            failed._cleanup_after_test()
        self.assertFalse(failed._passed)
        self.assertEqual(failed._abort_psu_off_results, {1: False, 2: True})
        self.assertEqual(failed_events[-2:], [
            ("write", ":OUTP CH2,OFF"),
            ("query", ":OUTP? CH2"),
        ])

    def test_run_all_safety_barrier_attempts_ch2_after_ch1_failure(self):
        worker, _events = self._worker()
        worker.psu._psu_resource_name = "USB::MOCK::PSU"
        worker.psu.ensure_channel_off = MagicMock(side_effect=(False, True))

        self.assertFalse(worker._force_psu_ch1_ch2_off())

        self.assertEqual(
            worker.psu.ensure_channel_off.call_args_list,
            [unittest.mock.call(1), unittest.mock.call(2)],
        )


class EquipmentSelfTestBackOCPTests(unittest.TestCase):
    def test_leave_cleanup_disables_and_verifies_ocp_on_all_channels(self):
        from screens.equipment_self_check_screen import _EquipmentLeaveCleanupThread

        lock = __import__("threading").RLock()
        events = []

        class Instrument:
            def write(self, command):
                events.append(("write", command))

            def query(self, command):
                events.append(("query", command))
                return "0"

        instrument = Instrument()
        owner = SimpleNamespace(psu_inst=instrument, psu_lock=lock)
        monitor = SimpleNamespace(
            _listeners=[], _psu_lock=lock,
            _invoke_timer_owner=MagicMock(return_value=True),
            _remove_dead_listener=MagicMock(return_value=True),
        )
        refresh = SimpleNamespace(wait=MagicMock(return_value=True))
        thread = _EquipmentLeaveCleanupThread(
            refresh, monitor, [], 0.0,
            psu_owner=owner, psu_lock=lock, psu_handle=instrument,
        )
        results = []
        thread.completed.connect(lambda ok, detail, _thread: results.append((ok, detail)))

        thread.run()

        for channel in (1, 2, 3):
            self.assertIn(("write", f"SOUR{channel}:CURR:PROT:STAT OFF"), events)
            self.assertIn(("query", f"SOUR{channel}:CURR:PROT:STAT?"), events)
        self.assertEqual(results, [(True, "")])


if __name__ == "__main__":
    unittest.main()
