"""Connect and retry preserve the process-wide APx API session."""

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from devices import apx_analyzer
from devices.device_monitor import _ApxReconnectThread
from screens import equipment_self_check_screen
from workers.connection_worker import ConnectionWorker


class ApxGlobalReuseTests(unittest.TestCase):
    def setUp(self):
        self.previous_apx = apx_analyzer.get_apx()

    def tearDown(self):
        apx_analyzer.set_apx(self.previous_apx)

    @staticmethod
    def healthy_session():
        return SimpleNamespace(
            Version=SimpleNamespace(SoftwareVersion="9.2"),
            IsDemoMode=False,
            OperatingMode="BenchMode",
        )

    def test_repeated_connect_reuses_same_healthy_object(self):
        session = self.healthy_session()
        apx_analyzer.set_apx(session)
        with patch.object(apx_analyzer, "APx500_Application") as constructor, \
             patch.object(apx_analyzer, "_apx_process_count", side_effect=AssertionError("unexpected process scan")), \
             patch.object(apx_analyzer, "close_apx", side_effect=AssertionError("must not close")):
            first = apx_analyzer.connect_apx()
            second = apx_analyzer.connect_apx()
        self.assertEqual(first, (True, session))
        self.assertEqual(second, (True, session))
        constructor.assert_not_called()
        self.assertIs(apx_analyzer.get_apx(), session)

    def test_equipment_cleanup_blocks_late_generator_on_request(self):
        worker = SimpleNamespace(_equipment_apx_cleanup_started=True)
        with patch.object(apx_analyzer, "get_apx_api",
                          side_effect=AssertionError("late ON must be rejected before API access")):
            with self.assertRaisesRegex(RuntimeError, "cleanup started"):
                apx_analyzer.generator_control(worker, state="ON")

    def test_missing_proxy_reuses_running_process_without_creating_project(self):
        apx_analyzer.set_apx(None)
        session = self.healthy_session()
        session.CreateNewProject = MagicMock()
        with patch.object(apx_analyzer, "_apx_process_count", side_effect=[1, 1]), \
             patch.object(apx_analyzer, "APx500_Application", return_value=session) as constructor:
            self.assertEqual(apx_analyzer.connect_apx(), (True, session))
        constructor.assert_called_once_with()
        session.CreateNewProject.assert_not_called()

    def test_running_process_is_not_published_when_operating_mode_probe_fails(self):
        apx_analyzer.set_apx(None)

        class IncompleteRemoteSession:
            Version = SimpleNamespace(SoftwareVersion="9.2.0.27")
            IsDemoMode = False

            @property
            def OperatingMode(self):
                raise RuntimeError("SerializationException: SbServices unavailable")

        candidate = IncompleteRemoteSession()
        with patch.object(apx_analyzer, "_apx_process_count", side_effect=[1, 1]), \
             patch.object(apx_analyzer, "APx500_Application", return_value=candidate):
            connected, handle = apx_analyzer.connect_apx()

        self.assertFalse(connected)
        self.assertIsNone(handle)
        self.assertIsNone(apx_analyzer.get_apx())
        self.assertIn("SbServices unavailable", apx_analyzer.APX_LAST_CONNECTION_DIAGNOSTIC)

    def test_missing_session_launches_once_only_when_process_is_absent(self):
        apx_analyzer.set_apx(None)
        session = self.healthy_session()
        session.CreateNewProject = MagicMock()
        session.Visible = True
        session.OperatingMode = None
        with patch.object(apx_analyzer, "_apx_process_count", return_value=0), \
             patch.object(apx_analyzer, "APx500_Application", return_value=session) as constructor, \
             patch.object(apx_analyzer.time, "sleep"):
            first = apx_analyzer.connect_apx()
            second = apx_analyzer.connect_apx()
        self.assertEqual(first, (True, session))
        self.assertEqual(second, (True, session))
        constructor.assert_called_once_with()
        session.CreateNewProject.assert_called_once_with()

    def test_unhealthy_session_is_retired_and_proxy_is_refreshed_without_exit(self):
        class BrokenVersion:
            @property
            def SoftwareVersion(self):
                raise RuntimeError("API transport failed")
        session = SimpleNamespace(Version=BrokenVersion(), Exit=MagicMock())
        replacement = self.healthy_session()
        replacement.CreateNewProject = MagicMock()
        apx_analyzer.set_apx(session)
        with patch.object(apx_analyzer, "APx500_Application", return_value=replacement) as constructor, \
             patch.object(apx_analyzer, "_apx_process_count", side_effect=[1, 1]):
            self.assertEqual(apx_analyzer.connect_apx(), (True, replacement))
        self.assertIs(apx_analyzer.get_apx(), replacement)
        session.Exit.assert_not_called()
        constructor.assert_called_once_with()
        replacement.CreateNewProject.assert_not_called()

    def test_recovery_does_not_kill_an_unowned_running_process(self):
        apx_analyzer.set_apx(None)
        screen = SimpleNamespace(log_signal=SimpleNamespace(emit=MagicMock()))
        candidate = self.healthy_session()
        candidate.IsDemoMode = True
        with patch.object(apx_analyzer, "_apx_process_count", side_effect=[1, 1]), \
             patch.object(apx_analyzer, "APx500_Application", return_value=candidate) as constructor, \
             patch.object(apx_analyzer, "kill_apx") as kill, \
             patch.object(apx_analyzer, "configure_apx") as configure:
            self.assertFalse(apx_analyzer._reconnect_apx(screen, False, attempt=1))
        kill.assert_not_called()
        constructor.assert_called_once_with()
        configure.assert_not_called()

    def test_device_monitor_closes_demo_waits_seven_seconds_and_relaunches(self):
        thread = _ApxReconnectThread()
        results = []
        thread.result.connect(lambda ok, reason: results.append((ok, reason)))
        replacement = self.healthy_session()
        def connect_and_publish(*_args, **_kwargs):
            apx_analyzer.set_apx(replacement)
            return True, replacement
        with patch.object(apx_analyzer, "close_apx", return_value=True) as close, \
             patch("devices.apx_analyzer.time.sleep") as sleep, \
             patch.object(apx_analyzer, "connect_apx", side_effect=connect_and_publish) as connect, \
             patch.object(apx_analyzer, "apx_session_health", side_effect=[
                 ("demo", "9.2", MagicMock()), ("healthy", "9.2", replacement),
             ]):
            thread.run()
        close.assert_called_once_with()
        self.assertAlmostEqual(sum(call.args[0] for call in sleep.call_args_list), 7.0)
        self.assertGreater(len(sleep.call_args_list), 1)
        connect.assert_called_once_with(None)
        self.assertEqual(results, [(True, "")])

    def test_device_monitor_does_not_relaunch_if_demo_application_will_not_close(self):
        thread = _ApxReconnectThread()
        results = []
        thread.result.connect(lambda ok, reason: results.append((ok, reason)))
        with patch.object(apx_analyzer, "apx_session_health", return_value=("demo", "9.2", MagicMock())), \
             patch.object(apx_analyzer, "close_apx", return_value=False) as close, \
             patch("devices.device_monitor.time.sleep") as sleep, \
             patch.object(apx_analyzer, "connect_apx") as connect:
            thread.run()
        close.assert_called_once_with()
        sleep.assert_not_called()
        connect.assert_not_called()
        self.assertEqual(results, [(False, "could not close APx demo-mode application: unknown error")])

    def test_worker_run_and_reset_do_not_close_apx(self):
        session = self.healthy_session()
        apx_analyzer.set_apx(session)
        with patch("workers.connection_worker.discover_power_supply", return_value=(False, None, None)), \
             patch("workers.connection_worker.time.sleep"), \
             patch("workers.connection_worker.scan_all_instruments", return_value={
                 "dmm": None, "oscilloscope": None, "_resource_manager": None,
             }), \
             patch("workers.connection_worker.connect_apx", return_value=(True, session)), \
             patch("workers.connection_worker.discover_microcontroller", return_value=False), \
             patch.object(apx_analyzer, "close_apx") as close:
            worker = ConnectionWorker()
            worker.run()
            self.assertIs(worker.apx_connection, session)
            worker.reset()
        close.assert_not_called()
        self.assertIs(worker.apx_connection, session)

    def test_connection_worker_reports_precise_apx_readiness_blocker(self):
        logs = []
        completions = []
        worker = ConnectionWorker()
        worker.log_signal.connect(lambda message, error: logs.append((message, error)))
        worker.connection_complete.connect(completions.append)
        with patch("workers.connection_worker.discover_power_supply", return_value=(False, None, None)), \
             patch("workers.connection_worker.time.sleep"), \
             patch("workers.connection_worker.scan_all_instruments", return_value={
                 "dmm": None, "oscilloscope": None, "_resource_manager": None,
             }), \
             patch("workers.connection_worker.connect_apx", return_value=(False, None)), \
             patch("workers.connection_worker.reconnect_apx_session", return_value=(False, None, "APx reports demo mode")) as recover, \
             patch("workers.connection_worker.get_apx", return_value=None), \
             patch("workers.connection_worker.discover_microcontroller", return_value=False):
            worker.run()

        self.assertIn(("Audio Analyzer unavailable: APx reports demo mode", True), logs)
        self.assertTrue(any(
            message.startswith("Connection phase blocked;")
            and "Audio Analyzer" in message for message, _error in logs
        ))
        self.assertEqual(completions, [False])
        self.assertEqual(recover.call_count, 2)
        self.assertEqual(
            [call.kwargs["force_refresh"] for call in recover.call_args_list],
            [True, False],
        )

    def test_equipment_self_tests_configure_apx_without_closing_session(self):
        screen_path = Path(equipment_self_check_screen.__file__)
        screen_tree = ast.parse(screen_path.read_text(encoding="utf-8"))
        worker_class = next(
            node for node in screen_tree.body
            if isinstance(node, ast.ClassDef) and node.name == "SelfTestWorker"
        )
        prestep = next(
            node for node in worker_class.body
            if isinstance(node, ast.FunctionDef) and node.name == "_pre_step_ch3_and_sync"
        )
        prestep_calls = {
            node.func.id if isinstance(node.func, ast.Name) else node.func.attr
            for node in ast.walk(prestep) if isinstance(node, ast.Call)
        }
        self.assertNotIn("close_apx", prestep_calls)

        project_root = screen_path.resolve().parents[1]
        test_functions = {
            "self_audio_analyser.py": "_run_audio_sequence",
            "self_oscilloscope.py": "_run_oscilloscope_measurements",
            "self_istj.py": "_run_pairing_test",
        }
        for module_name, function_name in test_functions.items():
            with self.subTest(module=module_name):
                tree = ast.parse((project_root / "tests" / module_name).read_text(encoding="utf-8"))
                test_function = next(
                    node for node in tree.body
                    if isinstance(node, ast.FunctionDef) and node.name == function_name
                )
                calls = [
                    node.func.id if isinstance(node.func, ast.Name) else node.func.attr
                    for node in ast.walk(test_function) if isinstance(node, ast.Call)
                ]
                self.assertEqual(calls.count("configure_apx"), 1)
                self.assertIn("generator_control", calls)

    def test_unowned_process_termination_is_refused(self):
        with patch.object(apx_analyzer.subprocess, "run") as process_run:
            self.assertFalse(apx_analyzer.kill_apx())
        process_run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
