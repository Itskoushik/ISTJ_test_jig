"""Mocked checks for startup diagnostics when a windowed build has no console."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from devices import apx_analyzer
from core.terminal_logging import safe_print
from core import paths


class WindowedStartupLoggingTests(unittest.TestCase):
    def test_missing_stdout_and_stderr_still_log_main_and_thread_exceptions(self):
        with tempfile.TemporaryDirectory() as directory:
            env = os.environ.copy()
            env["LOCALAPPDATA"] = directory
            env.pop("APPDATA", None)
            script = r'''
import sys
import threading
from types import SimpleNamespace
sys.stdout = None
sys.stderr = None
from core.bootstrap_logging import install_startup_logging
path = install_startup_logging()
print("windowed stdout diagnostic", flush=True)
try:
    raise RuntimeError("startup traceback sentinel")
except RuntimeError:
    exc_type, exc, tb = sys.exc_info()
    sys.excepthook(exc_type, exc, tb)
def thread_failure():
    try:
        raise ValueError("worker traceback sentinel")
    except ValueError:
        exc_type, exc, tb = sys.exc_info()
        threading.excepthook(SimpleNamespace(
            thread=SimpleNamespace(name="mock-worker"),
            exc_type=exc_type, exc_value=exc, exc_traceback=tb,
        ))
thread_failure()
sys.stdout.flush()
sys.stderr.flush()
'''
            result = subprocess.run(
                [sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[2],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            log_path = Path(directory) / "Harvel Systems" / "ISTJ" / "logs" / "istj_startup.log"
            log = log_path.read_text(encoding="utf-8")
            self.assertIn("INFO     [__main__] windowed stdout diagnostic", log)
            self.assertIn("ERROR    [exception] Uncaught main-thread exception", log)
            self.assertIn("RuntimeError: startup traceback sentinel", log)
            self.assertIn("ERROR    [exception] Uncaught exception in thread mock-worker", log)
            self.assertIn("ValueError: worker traceback sentinel", log)
            self.assertRegex(log, r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} INFO")

    def test_safe_print_does_not_raise_when_stdout_is_missing(self):
        with patch("core.terminal_logging.sys.stdout", None), \
             patch("core.terminal_logging.logging.getLogger") as get_logger:
            safe_print("no-console diagnostic")
        get_logger.assert_called_once_with("istj")
        get_logger.return_value.info.assert_called_once()

    def test_runtime_paths_are_absolute_and_separate_from_the_bundle(self):
        self.assertTrue(paths.BUNDLE_DIR.is_absolute())
        self.assertTrue(paths.APP_DATA_DIR.is_absolute())
        self.assertTrue(paths.LOGS_DIR.is_absolute())
        self.assertNotEqual(paths.APP_DATA_DIR, paths.BUNDLE_DIR)
        self.assertEqual(paths.RESOURCES_DIR, paths.BUNDLE_DIR / "resourses")

    def test_apx_import_failure_is_reported_as_connection_failure_not_import_crash(self):
        messages = []
        with patch.object(apx_analyzer, "APX_API_AVAILABLE", False), \
             patch.object(apx_analyzer, "APX_API_IMPORT_ERROR", ImportError("mock APx API missing")):
            connected, handle = apx_analyzer.connect_apx(
                lambda message, is_error: messages.append((message, is_error))
            )
        self.assertFalse(connected)
        self.assertIsNone(handle)
        self.assertEqual(messages, [("APx Connection Failed", True)])


if __name__ == "__main__":
    unittest.main()
