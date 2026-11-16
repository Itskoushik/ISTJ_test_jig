"""Regression checks that confirmed abort never joins or shuts down hardware on the GUI thread."""

import ast
import unittest
from pathlib import Path
from core.worker_coordination import wait_for_worker
from tests.unit_test.source_reading import read_python_source


ROOT = Path(__file__).resolve().parents[2]


def _class_nodes(source_path):
    tree = ast.parse(read_python_source(source_path))
    return {
        node.name: node for node in tree.body
        if isinstance(node, ast.ClassDef)
    }


def _methods(source_path, class_name):
    cls = _class_nodes(source_path)[class_name]
    return {
        node.name: node for node in cls.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _called_attribute_names(node):
    return {
        call.func.attr
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
    }


class AbortGuiNonblockingTests(unittest.TestCase):
    def test_abort_button_only_requests_abort_and_starts_background_wait(self):
        cases = (
            ("screens/single_test_interface.py", "SingleTestScreen"),
            ("screens/full_test_screen.py", "FullTestScreen"),
        )
        for relative_path, class_name in cases:
            with self.subTest(screen=class_name):
                methods = _methods(ROOT / relative_path, class_name)
                calls = _called_attribute_names(methods["abort_test"])
                self.assertNotIn("wait", calls)
                self.assertNotIn("_stop_worker_thread", calls)
                self.assertNotIn("_abort_shutdown_psu_ch1_ch2", calls)
                self.assertIn("_launch_abort_wait_coordinator", calls)
                launch_names = {
                    node.id for node in ast.walk(methods["abort_test"])
                    if isinstance(node, ast.Name)
                }
                self.assertNotIn("AbortWaitThread", launch_names)
                launch_calls = _called_attribute_names(methods["_launch_abort_wait_coordinator"])
                self.assertIn("start", launch_calls)

    def test_cleanup_waits_only_in_the_background_abort_worker(self):
        for relative_path, class_name in (
            ("screens/single_test_interface.py", "SingleTestScreen"),
            ("screens/full_test_screen.py", "FullTestScreen"),
        ):
            with self.subTest(screen=class_name):
                methods = _methods(ROOT / relative_path, class_name)
                handler_calls = _called_attribute_names(methods["_on_abort_workers_stopped"])
                self.assertIn("_show_abort_save_dialog", handler_calls)
                classes = _class_nodes(ROOT / relative_path)
                wait_method = next(
                    node for node in classes["AbortWaitThread"].body
                    if isinstance(node, ast.FunctionDef) and node.name == "_run_coordinator"
                )
                coordinator_calls = _called_attribute_names(wait_method)
                coordinator_names = {
                    node.id for node in ast.walk(wait_method) if isinstance(node, ast.Name)
                }
                self.assertIn("wait_for_worker", coordinator_names)
                self.assertIn("acquire_reconnect_lock", coordinator_names)
                report_method = methods["_save_aborted_report"]
                report_calls = _called_attribute_names(report_method)
                self.assertNotIn("currentText", report_calls)
                self.assertNotIn("is_junction_box_mode", report_calls)
                self.assertNotIn("QMessageBox", {
                    node.id for node in ast.walk(report_method)
                    if isinstance(node, ast.Name)
                })
                report_attributes = {
                    node.attr for node in ast.walk(report_method)
                    if isinstance(node, ast.Attribute)
                }
                self.assertNotIn("alhx_serial", report_attributes)
                self.assertNotIn("jbox_serial", report_attributes)
                report_worker = next(
                    node for node in classes["AbortReportThread"].body
                    if isinstance(node, ast.FunctionDef) and node.name == "run"
                )
                self.assertIn("_save_aborted_report", _called_attribute_names(report_worker))

    def test_delayed_worker_completion_restarts_pending_coordinator(self):
        for relative_path, class_name in (
            ("screens/single_test_interface.py", "SingleTestScreen"),
            ("screens/full_test_screen.py", "FullTestScreen"),
        ):
            with self.subTest(screen=class_name):
                methods = _methods(ROOT / relative_path, class_name)
                connect = methods["_connect_abort_worker_completion_signals"]
                connect_attributes = {
                    node.attr for node in ast.walk(connect)
                    if isinstance(node, ast.Attribute)
                }
                self.assertIn("finished", connect_attributes)
                callback = methods["_on_abort_active_worker_finished"]
                callback_calls = _called_attribute_names(callback)
                self.assertIn("_launch_abort_wait_coordinator", callback_calls)
                timeout_handler = methods["_on_abort_workers_stopped"]
                self.assertIn("30000 ms waiting for", ast.unparse(timeout_handler))

    def test_wait_timeout_is_recoverable_after_worker_finishes(self):
        class DelayedWorker:
            running = True

            def isRunning(self):
                return self.running

            def wait(self, _timeout):
                return not self.running

        worker = DelayedWorker()
        with self.assertRaisesRegex(TimeoutError, "test worker"):
            wait_for_worker(worker, "test worker", timeout_ms=1)
        worker.running = False
        self.assertTrue(wait_for_worker(worker, "test worker", timeout_ms=1))


if __name__ == "__main__":
    unittest.main()
