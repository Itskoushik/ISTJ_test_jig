import ast
from pathlib import Path
import unittest

from screens import full_test_screen, single_test_interface
from tests.unit_test.source_reading import read_python_source


class TestScreenDeviceMonitorIsolationTests(unittest.TestCase):
    FORBIDDEN_NAMES = {
        "DeviceMonitor",
        "device_monitor",
        "note_ch3_output_state",
        "refresh_for_self_test",
        "refresh_dmm_after_test_return",
        "pause_for_self_test",
        "resume_after_self_test",
        "_release_startup_monitor",
        "allow_ch3_recovery",
        "_active_monitor",
        "_abort_device_monitor",
        "_startup_device_monitor",
        "device_listeners",
        "start_device_monitoring",
    }

    def test_single_and_full_test_sources_have_no_monitor_hooks(self):
        for module in (single_test_interface, full_test_screen):
            with self.subTest(module=module.__name__):
                source = read_python_source(module.__file__)
                tree = ast.parse(source)
                identifiers = {
                    node.id for node in ast.walk(tree) if isinstance(node, ast.Name)
                }
                attributes = {
                    node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
                }
                self.assertFalse(self.FORBIDDEN_NAMES.intersection(identifiers | attributes))

    def test_navigation_does_not_inject_monitor_into_full_test(self):
        main_path = Path(__file__).resolve().parents[2] / "main3.py"
        tree = ast.parse(read_python_source(main_path))
        full_test_calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "FullTestScreen"
        ]
        self.assertTrue(full_test_calls)
        for call in full_test_calls:
            self.assertNotIn("device_monitor", {kw.arg for kw in call.keywords})


if __name__ == "__main__":
    unittest.main()
