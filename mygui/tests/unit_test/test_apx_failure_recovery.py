"""Regression tests for APx session reuse and transport-loss handling."""

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from devices import apx_analyzer
from core import apx_recovery


class ApxFailureRecoveryTests(unittest.TestCase):
    def setUp(self):
        self._last_gen_state = apx_recovery._last_gen_state.copy()

    def tearDown(self):
        apx_recovery._last_gen_state.clear()
        apx_recovery._last_gen_state.update(self._last_gen_state)

    def test_apx_recovery_wait_returns_aborted_without_operator_choice(self):
        screen = SimpleNamespace(abort_event=threading.Event())
        coordinator = apx_recovery.APxRecoveryCoordinator.__new__(
            apx_recovery.APxRecoveryCoordinator
        )
        coordinator.screen = screen
        coordinator._req_event = threading.Event()
        coordinator._done_event = threading.Event()
        coordinator._result = "ok"
        result = []
        waiter = threading.Thread(target=lambda: result.append(
            coordinator.show_and_wait("APx recovery", "waiting", "ok")
        ))
        waiter.start()
        self.assertTrue(coordinator._req_event.wait(1))
        screen.abort_event.set()
        waiter.join(1)
        self.assertFalse(waiter.is_alive())
        self.assertEqual(result, ["aborted"])
        self.assertFalse(coordinator._req_event.is_set())

    def test_apx_recovery_does_not_display_a_queued_dialog_after_abort(self):
        screen = SimpleNamespace(abort_event=threading.Event())
        screen.abort_event.set()
        coordinator = apx_recovery.APxRecoveryCoordinator.__new__(
            apx_recovery.APxRecoveryCoordinator
        )
        coordinator.screen = screen
        coordinator._req_event = threading.Event()
        coordinator._req_event.set()
        coordinator._done_event = threading.Event()
        coordinator._result = "ok"
        coordinator._build_and_exec_dialog = MagicMock()
        coordinator._tick()
        coordinator._build_and_exec_dialog.assert_not_called()
        self.assertTrue(coordinator._done_event.is_set())
        self.assertEqual(coordinator._result, "aborted")

    def test_station_configuration_reuses_existing_application_session(self):
        previous = apx_analyzer.apx
        session = SimpleNamespace(
            Version=SimpleNamespace(SoftwareVersion="9.2"),
            IsDemoMode=False,
            BenchMode=MagicMock(),
        )
        screen = SimpleNamespace(_emit_startup_hardware_status=MagicMock())
        try:
            apx_analyzer.apx = session
            with patch.object(apx_analyzer, "connect_apx") as connect, \
                 patch.object(apx_analyzer, "kill_apx") as kill, \
                 patch.object(apx_analyzer, "APx500_Application") as constructor, \
                 patch.object(apx_analyzer.time, "sleep") as sleep:
                self.assertTrue(apx_analyzer.configure_apx(screen))
                self.assertTrue(apx_analyzer.configure_apx(screen))
            connect.assert_not_called()
            kill.assert_not_called()
            constructor.assert_not_called()
            sleep.assert_not_called()
            self.assertIs(apx_analyzer.get_apx(), session)
            self.assertEqual(session.BenchMode.Setup.AnalogInput.SetTermination.call_count, 2)
        finally:
            apx_analyzer.apx = previous

    def test_missing_station_session_has_one_controlled_connect_attempt(self):
        previous = apx_analyzer.apx
        session = MagicMock()
        session.Version.SoftwareVersion = "test"
        session.IsDemoMode = False
        screen = SimpleNamespace(_emit_startup_hardware_status=MagicMock())
        try:
            apx_analyzer.apx = None
            with patch.object(apx_analyzer, "connect_apx", return_value=(True, session)) as connect:
                self.assertTrue(apx_analyzer.configure_apx(screen))
            connect.assert_called_once_with(None)
            self.assertIs(apx_analyzer.get_apx(), session)
        finally:
            apx_analyzer.apx = previous

    def test_unhealthy_station_session_is_not_relaunched_for_configuration(self):
        class BrokenVersion:
            @property
            def SoftwareVersion(self):
                raise RuntimeError("APx API transport failed")

        previous = apx_analyzer.apx
        session = SimpleNamespace(Version=BrokenVersion(), Exit=MagicMock())
        screen = SimpleNamespace(_emit_startup_hardware_status=MagicMock())
        try:
            apx_analyzer.apx = session
            with patch.object(apx_analyzer, "connect_apx") as connect, \
                 patch.object(apx_analyzer, "APx500_Application") as constructor:
                self.assertFalse(apx_analyzer.configure_apx(screen))
            connect.assert_not_called()
            constructor.assert_not_called()
            session.Exit.assert_not_called()
            self.assertIsNone(apx_analyzer.get_apx())
        finally:
            apx_analyzer.apx = previous

    def test_unhealthy_proxy_reattaches_to_running_process_without_new_project(self):
        previous = apx_analyzer.apx
        candidate = MagicMock()
        candidate.Version.SoftwareVersion = "9.2"
        candidate.IsDemoMode = False
        try:
            apx_analyzer.apx = None
            with patch.object(apx_analyzer, "apx_session_health", return_value=("unhealthy", None, None)), \
                 patch.object(apx_analyzer, "_apx_process_count", return_value=1), \
                 patch.object(apx_analyzer, "APx500_Application", return_value=candidate) as constructor:
                connected, session = apx_analyzer.connect_apx()
            self.assertTrue(connected)
            self.assertIs(session, candidate)
            self.assertIs(apx_analyzer.get_apx(), candidate)
            constructor.assert_called_once_with()
            candidate.CreateNewProject.assert_not_called()
        finally:
            apx_analyzer.apx = previous

    def test_missing_process_uses_one_new_session_and_creates_one_project(self):
        previous = apx_analyzer.apx
        candidate = MagicMock()
        candidate.Version.SoftwareVersion = "9.2"
        candidate.IsDemoMode = False
        try:
            apx_analyzer.apx = None
            with patch.object(apx_analyzer, "apx_session_health", return_value=("missing", None, None)), \
                 patch.object(apx_analyzer, "_apx_process_count", return_value=0), \
                 patch.object(apx_analyzer, "APx500_Application", return_value=candidate) as constructor, \
                 patch.object(apx_analyzer.time, "sleep"):
                connected, session = apx_analyzer.connect_apx()
            self.assertTrue(connected)
            self.assertIs(session, candidate)
            constructor.assert_called_once_with()
            candidate.CreateNewProject.assert_called_once_with()
        finally:
            apx_analyzer.apx = previous

    def test_generator_off_command_does_not_query_state(self):
        writes = []
        class Generator:
            AutoOn = True

            @property
            def On(self):
                raise AssertionError("generator state readback is forbidden")

            @On.setter
            def On(self, value):
                writes.append(value)
        generator = Generator()
        session = SimpleNamespace(
            Version=SimpleNamespace(SoftwareVersion="test"), IsDemoMode=False,
            BenchMode=SimpleNamespace(Generator=generator),
        )
        previous = apx_analyzer.apx
        try:
            apx_analyzer.apx = session
            self.assertTrue(apx_analyzer.generator_control(None, state="off"))
            self.assertEqual(writes, [False])
        finally:
            apx_analyzer.apx = previous

    def test_socket_exception_marks_session_unhealthy_and_propagates(self):
        meters = SimpleNamespace(GetReadings=MagicMock(
            side_effect=RuntimeError("SocketException: remote APx endpoint unavailable")
        ))
        generator = SimpleNamespace(AutoOn=False, On=False)
        session = SimpleNamespace(
            Version=SimpleNamespace(SoftwareVersion="test"), IsDemoMode=False,
            BenchMode=SimpleNamespace(Generator=generator, Meters=meters),
        )
        previous = apx_analyzer.apx
        screen = SimpleNamespace(log_signal=SimpleNamespace(emit=MagicMock()))
        try:
            apx_analyzer.apx = session
            with patch.object(apx_analyzer.time, "sleep"):
                with self.assertRaisesRegex(RuntimeError, "SocketException"):
                    apx_analyzer.read_apx_meter(screen)
            self.assertIsNone(apx_analyzer.apx)
            meters.GetReadings.assert_called_once()
        finally:
            apx_analyzer.apx = previous


    def _run_recovery_for_generator_state(self, confirmed_state):
        psu_handle = object()
        screen = SimpleNamespace(
            abort_event=threading.Event(),
            _psu_ready_event=threading.Event(),
            is_junction_box_mode=lambda: False,
            psu_owner=SimpleNamespace(psu_inst=psu_handle, psu_session_generation=12),
        )
        screen._psu_ready_event.set()
        coordinator = SimpleNamespace(show_and_wait=MagicMock(return_value="yes"))
        generator = MagicMock()
        apx_recovery._last_gen_state.update(
            level="1 Vrms", frequency=1000, confirmed_state=confirmed_state
        )
        with patch.object(apx_recovery, "_coordinator", coordinator), \
             patch.object(apx_recovery, "_original_gen_control", generator), \
             patch("devices.apx_analyzer.reconnect_apx_session", return_value=(True, object(), "mock session ready")) as reconnect, \
             patch("devices.apx_analyzer.configure_apx", return_value=True), \
             patch("devices.apx_analyzer.read_generator_state", return_value=confirmed_state == "on"):
            self.assertTrue(apx_recovery._run_apx_recovery(
                screen, False
            ))
        self.assertTrue(reconnect.call_args.kwargs["force_refresh"])
        self.assertFalse(reconnect.call_args.kwargs.get("recovery_lock_owned", False))
        self.assertIs(screen.psu_owner.psu_inst, psu_handle)
        self.assertEqual(screen.psu_owner.psu_session_generation, 12)
        return generator

    def test_generator_off_recovery_never_enables_output_and_verifies_off(self):
        generator = self._run_recovery_for_generator_state("off")
        self.assertFalse(any(call.kwargs.get("state") == "on" for call in generator.call_args_list))
        self.assertFalse(any(call.kwargs.get("state") == "off" for call in generator.call_args_list))

    def _recover_with_required_state(self, required_state, readbacks, *, measurement=False):
        screen = SimpleNamespace(
            abort_event=threading.Event(), _psu_ready_event=threading.Event(),
            is_junction_box_mode=lambda: False,
        )
        screen._psu_ready_event.set()
        coordinator = SimpleNamespace(show_and_wait=MagicMock(return_value="yes"))
        events = []

        def generator(_screen, level=None, frequency=None, state=None, gen_scale=None):
            events.append(("setpoints" if level is not None or frequency is not None else state,
                           level, frequency))
            return True

        apx_recovery._last_gen_state.update(
            level="1 Vrms", frequency=1000, confirmed_state="off",
            required_state=required_state,
        )
        with patch.object(apx_recovery, "_coordinator", coordinator), \
             patch.object(apx_recovery, "_original_gen_control", side_effect=generator), \
             patch("devices.apx_analyzer.reconnect_apx_session", return_value=(True, object(), "mock session ready")), \
             patch("devices.apx_analyzer.configure_apx", return_value=True), \
             patch("devices.apx_analyzer.read_generator_state", side_effect=readbacks), \
             patch.object(apx_recovery, "_worker_diagnostic"):
            recovered = apx_recovery._run_apx_recovery(
                screen, False, measurement_interrupted=measurement,
            )
        return recovered, events, screen

    def test_tuning_recovery_restores_setpoints_before_required_on(self):
        recovered, events, screen = self._recover_with_required_state(
            "on", [False, True],
        )
        self.assertTrue(recovered)
        self.assertFalse(screen.abort_event.is_set())
        self.assertEqual(events[0], ("setpoints", "1 Vrms", 1000))
        self.assertEqual(events[1][0], "on")

    def test_tuning_recovery_does_not_toggle_generator_already_on(self):
        recovered, events, _ = self._recover_with_required_state("on", [True])
        self.assertTrue(recovered)
        self.assertEqual(events, [("setpoints", "1 Vrms", 1000)])

    def test_tuning_required_off_is_not_overwritten_by_measurement_cleanup(self):
        recovered, events, _ = self._recover_with_required_state(
            "off", [False], measurement=True,
        )
        self.assertTrue(recovered)
        self.assertEqual(events, [("setpoints", "1 Vrms", 1000)])

    def test_active_tuning_recovery_restores_on_then_retries_interrupted_measurement(self):
        screen = SimpleNamespace(
            abort_event=threading.Event(), _psu_ready_event=threading.Event(),
            is_junction_box_mode=lambda: False,
        )
        screen._psu_ready_event.set()
        coordinator = SimpleNamespace(show_and_wait=MagicMock(return_value="yes"))
        events = []
        result = {"value": 1.234, "observation": "1.234 Vrms", "result": "PASS"}

        def generator(_screen, level=None, frequency=None, state=None, gen_scale=None):
            events.append("setpoints" if level is not None or frequency is not None else state)
            return True

        apx_recovery._last_gen_state.update(
            level="1 Vrms", frequency=1000, confirmed_state=None,
            required_state="on",
        )
        read = MagicMock(side_effect=[RuntimeError("SocketException: lost APx"), result])
        wrapper = apx_recovery._make_read_apx_wrapper(read)
        with patch.object(apx_recovery, "_coordinator", coordinator), \
             patch.object(apx_recovery, "_original_gen_control", side_effect=generator), \
             patch("devices.apx_analyzer.reconnect_apx_session", return_value=(True, object(), "mock session ready")), \
             patch("devices.apx_analyzer.configure_apx", return_value=True), \
             patch("devices.apx_analyzer.read_generator_state", side_effect=[False, True]), \
             patch.object(apx_recovery, "_worker_diagnostic"):
            actual = wrapper(screen, "Tuning measurement")

        self.assertIs(actual, result)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(events, ["setpoints", "on"])
        self.assertFalse(screen.abort_event.is_set())

    def test_abort_does_not_restore_required_generator_on(self):
        screen = SimpleNamespace(
            abort_event=threading.Event(), _psu_ready_event=threading.Event(),
            is_junction_box_mode=lambda: False,
        )
        screen._psu_ready_event.set()
        screen.abort_event.set()
        coordinator = SimpleNamespace(show_and_wait=MagicMock(return_value="yes"))
        apx_recovery._last_gen_state.update(
            level="1 Vrms", frequency=1000, required_state="on",
        )
        with patch.object(apx_recovery, "_coordinator", coordinator), \
             patch.object(apx_recovery, "_original_gen_control") as generator, \
             patch("devices.apx_analyzer.reconnect_apx_session", return_value=(True, object(), "mock session ready")), \
             patch("devices.apx_analyzer.configure_apx", return_value=True), \
             patch.object(apx_recovery, "_worker_diagnostic"):
            self.assertFalse(apx_recovery._run_apx_recovery(screen, False))
        self.assertFalse(any(c.kwargs.get("state") == "on" for c in generator.call_args_list))

    def test_generator_on_recovery_restores_only_explicit_on_intent(self):
        generator = self._run_recovery_for_generator_state("on")
        # The mocked readback is already ON, so recovery must not toggle it.
        self.assertFalse(any(call.kwargs.get("state") in ("on", "off") for call in generator.call_args_list))

    def test_measurement_recovery_preserves_explicit_off_intent(self):
        generator = self._run_recovery_for_generator_state("off")
        self.assertFalse(any(call.kwargs.get("state") in ("on", "off") for call in generator.call_args_list))

    def test_interrupted_measurement_recovers_then_returns_retried_reading(self):
        screen = SimpleNamespace(
            abort_event=threading.Event(), _psu_ready_event=threading.Event(),
            is_junction_box_mode=lambda: False,
        )
        screen._psu_ready_event.set()
        generator = MagicMock()
        coordinator = SimpleNamespace(show_and_wait=MagicMock(return_value="yes"))
        with patch.object(apx_recovery, "_coordinator", coordinator), \
             patch.object(apx_recovery, "_original_gen_control", generator), \
             patch("devices.apx_analyzer.reconnect_apx_session", return_value=(True, object(), "mock session ready")), \
             patch("devices.apx_analyzer.configure_apx", return_value=True), \
             patch("devices.apx_analyzer.read_generator_state", return_value=False):
            reading = {"value": 1.25, "observation": "1.25 Vrms", "result": "PASS"}
            read = MagicMock(side_effect=[RuntimeError("SocketException: lost APx"), reading])
            wrapper = apx_recovery._make_read_apx_wrapper(read)
            result = wrapper(screen, "Audio test")
        self.assertIs(result, reading)
        self.assertEqual(read.call_count, 2)
        self.assertFalse(screen.abort_event.is_set())
        self.assertEqual(generator.call_args.kwargs["state"], "off")

    def test_failed_retried_measurement_aborts_without_fabricating_a_reading(self):
        screen = SimpleNamespace(
            abort_event=threading.Event(), is_junction_box_mode=lambda: False,
            _psu_ready_event=threading.Event(),
        )
        screen._psu_ready_event.set()
        read = MagicMock(side_effect=RuntimeError("SocketException: lost APx"))
        wrapper = apx_recovery._make_read_apx_wrapper(read)
        with patch.object(apx_recovery, "_run_apx_recovery", return_value=True):
            result = wrapper(screen, "Audio test")
        self.assertEqual(read.call_count, 2)
        self.assertTrue(screen.abort_event.is_set())
        self.assertEqual(result["result"], "FAIL")
        self.assertIsNone(result["value"])

    def test_failed_off_request_is_resolved_by_readback_and_corrected_only_if_still_on(self):
        screen = SimpleNamespace(
            abort_event=threading.Event(), _psu_ready_event=threading.Event(),
            is_junction_box_mode=lambda: False,
        )
        screen._psu_ready_event.set()
        coordinator = SimpleNamespace(show_and_wait=MagicMock(return_value="yes"))
        generator = MagicMock()
        with patch.object(apx_recovery, "_coordinator", coordinator), \
             patch.object(apx_recovery, "_original_gen_control", generator), \
             patch("devices.apx_analyzer.reconnect_apx_session", return_value=(True, object(), "mock session ready")), \
             patch("devices.apx_analyzer.configure_apx", return_value=True), \
             patch("devices.apx_analyzer.read_generator_state", side_effect=[True, False]):
            self.assertTrue(apx_recovery._run_apx_recovery(
                screen, False, failed_generator_request="off",
            ))
        self.assertEqual([c.kwargs.get("state") for c in generator.call_args_list], ["off"])
        self.assertEqual(apx_recovery._last_gen_state["confirmed_state"], "off")

    def test_generator_wrapper_accepts_confirmed_on_readback_without_replay(self):
        screen = SimpleNamespace(
            abort_event=threading.Event(), is_junction_box_mode=lambda: False,
        )
        original = MagicMock(side_effect=RuntimeError("SocketException: lost APx"))
        wrapper = apx_recovery._make_gen_control_wrapper(original)
        with patch.object(apx_recovery, "_run_apx_recovery", return_value=True), \
             patch("devices.apx_analyzer.read_generator_state", return_value=True):
            result = wrapper(screen, state="on")
        self.assertTrue(result)
        self.assertFalse(screen.abort_event.is_set())
        self.assertEqual(original.call_count, 1)
        self.assertEqual(apx_recovery._last_gen_state["confirmed_state"], "on")

    def test_generator_off_recovery_returns_success_for_confirmed_off_readback(self):
        screen = SimpleNamespace(
            abort_event=threading.Event(), is_junction_box_mode=lambda: False,
        )
        original = MagicMock(side_effect=RuntimeError("SocketException: lost APx"))
        wrapper = apx_recovery._make_gen_control_wrapper(original)
        with patch.object(apx_recovery, "_run_apx_recovery", return_value=True), \
             patch("devices.apx_analyzer.read_generator_state", return_value=False):
            result = wrapper(screen, state="off")
        self.assertTrue(result)
        self.assertFalse(screen.abort_event.is_set())
        self.assertEqual(original.call_count, 1)
        self.assertEqual(apx_recovery._last_gen_state["confirmed_state"], "off")

    def test_generator_setpoint_failure_retries_exact_combined_request(self):
        screen = SimpleNamespace(
            abort_event=threading.Event(), is_junction_box_mode=lambda: False,
        )
        original = MagicMock(side_effect=[RuntimeError("SocketException: lost APx"), True])
        wrapper = apx_recovery._make_gen_control_wrapper(original)
        with patch.object(apx_recovery, "_run_apx_recovery", return_value=True):
            result = wrapper(screen, level="250 mVrms", frequency=1200, gen_scale=2.0)
        self.assertTrue(result)
        self.assertEqual(original.call_count, 2)
        retry = original.call_args_list[1]
        self.assertEqual(retry.kwargs["level"], "250 mVrms")
        self.assertEqual(retry.kwargs["frequency"], 1200)
        self.assertIsNone(retry.kwargs["state"])
        self.assertEqual(retry.kwargs["gen_scale"], 2.0)
        self.assertFalse(screen.abort_event.is_set())

    def test_generator_wrapper_records_state_only_after_successful_api_call(self):
        screen = SimpleNamespace(abort_event=threading.Event())
        for state in ("on", "off"):
            with self.subTest(state=state):
                api_result = True
                original = MagicMock(return_value=api_result)
                wrapper = apx_recovery._make_gen_control_wrapper(original)
                self.assertTrue(wrapper(screen, state=state))
                self.assertEqual(apx_recovery._last_gen_state["requested_state"], state)
                self.assertEqual(
                    apx_recovery._last_gen_state["confirmed_state"],
                    "on" if state == "on" else None,
                )

    def test_generator_on_readback_false_records_off_and_returns_failure(self):
        screen = SimpleNamespace(abort_event=threading.Event())
        wrapper = apx_recovery._make_gen_control_wrapper(MagicMock(return_value=False))
        self.assertFalse(wrapper(screen, state="on"))
        self.assertEqual(apx_recovery._last_gen_state["confirmed_state"], "off")

    def test_configuration_failure_prevents_recovery_success(self):
        screen = SimpleNamespace(
            abort_event=threading.Event(), _psu_ready_event=threading.Event(),
            is_junction_box_mode=lambda: False,
        )
        screen._psu_ready_event.set()
        coordinator = SimpleNamespace(show_and_wait=MagicMock(return_value="yes"))
        with patch.object(apx_recovery, "_coordinator", coordinator), \
             patch("devices.apx_analyzer.reconnect_apx_session", return_value=(True, object(), "mock session ready")), \
             patch("devices.apx_analyzer.configure_apx", return_value=False), \
             patch("devices.apx_analyzer.read_generator_state") as read_state:
            self.assertFalse(apx_recovery._run_apx_recovery(screen, False))
        self.assertTrue(screen.abort_event.is_set())
        read_state.assert_not_called()

    def test_two_concurrent_connects_publish_one_application_proxy(self):
        previous = apx_analyzer.apx
        candidate = MagicMock()
        candidate.Version.SoftwareVersion = "9.2"
        candidate.IsDemoMode = False

        def health():
            if apx_analyzer.get_apx() is candidate:
                return "healthy", "9.2", candidate
            return "missing", None, None

        results = []
        threads = [threading.Thread(target=lambda: results.append(apx_analyzer.connect_apx()))
                   for _ in range(2)]
        try:
            apx_analyzer.set_apx(None)
            with patch.object(apx_analyzer, "apx_session_health", side_effect=health), \
                 patch.object(apx_analyzer, "_apx_process_count", return_value=0), \
                 patch.object(apx_analyzer, "APx500_Application", return_value=candidate) as constructor, \
                 patch.object(apx_analyzer.time, "sleep"):
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(2)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            self.assertEqual(results, [(True, candidate), (True, candidate)])
            constructor.assert_called_once_with()
            candidate.CreateNewProject.assert_called_once_with()
            self.assertIs(apx_analyzer.get_apx(), candidate)
        finally:
            apx_analyzer.apx = previous

    def test_failed_recovery_returns_no_fabricated_measurement(self):
        failing_read = MagicMock(side_effect=RuntimeError("SocketException: lost APx"))
        screen = SimpleNamespace(
            abort_event=threading.Event(), is_junction_box_mode=lambda: False,
            _psu_ready_event=threading.Event(),
        )
        wrapper = apx_recovery._make_read_apx_wrapper(failing_read)
        with patch.object(apx_recovery, "_run_apx_recovery", return_value=False):
            result = wrapper(screen, "Audio test")
        self.assertIsNone(result["value"])
        self.assertIn("APX COMMUNICATION FAILURE", result["observation"])
        self.assertEqual(result["result"], "FAIL")
        self.assertEqual(failing_read.call_count, 1)


if __name__ == "__main__":
    unittest.main()
