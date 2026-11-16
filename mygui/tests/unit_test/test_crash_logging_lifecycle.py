"""Crash logging is installed at application startup, not module import."""

import builtins
import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


class CrashLoggingLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main3 = importlib.import_module("main3")

    def tearDown(self):
        self.main3.close_crash_logging()

    def test_import_does_not_open_user_profile_log(self):
        # Import the module afresh while making any Path.home() access fail.
        # Crash log setup must only happen in the executable entry point.
        module = sys.modules.pop("main3", None)
        try:
            with patch.object(Path, "home", side_effect=AssertionError("home accessed during import")):
                imported = importlib.import_module("main3")
            self.assertIsNone(imported._crash_log)
        finally:
            sys.modules.pop("main3", None)
            if module is not None:
                sys.modules["main3"] = module

    def test_install_is_idempotent_and_close_releases_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            log_path = Path(temp_dir) / "hal_crash.log"
            stream = self.main3.install_crash_logging(log_path)
            self.assertFalse(stream.closed)
            self.assertIs(self.main3.install_crash_logging(log_path), stream)
            stream.write("crash logging test\n")
            self.main3.close_crash_logging()
            self.main3.close_crash_logging()

            self.assertTrue(stream.closed)
            self.assertIn("crash logging test", log_path.read_text(encoding="utf-8"))
            self.assertIsNone(self.main3._crash_log)

    def test_install_does_not_suppress_destination_errors(self):
        with patch.object(builtins, "open", side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(PermissionError, "denied"):
                self.main3.install_crash_logging(Path("unwritable") / "hal_crash.log")
        self.assertIsNone(self.main3._crash_log)


if __name__ == "__main__":
    unittest.main()
