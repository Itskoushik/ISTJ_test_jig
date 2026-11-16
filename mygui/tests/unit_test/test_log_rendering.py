"""Regression tests for Single Test and Full Test Running Logs rendering."""

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import inspect
import ast
import unittest
from types import MethodType
from unittest.mock import MagicMock

from PyQt5.QtWidgets import QApplication, QTextEdit

from core.log_rendering import validate_log_patterns
from screens import full_test_screen, single_test_interface


class LogRenderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.screen_types = (
            single_test_interface.SingleTestScreen,
            full_test_screen.FullTestScreen,
        )

    def _screen(self, screen_type):
        screen = type("LogScreenHarness", (), {})()
        screen.logger = MagicMock()
        screen.logs_history = []
        screen.log_text = QTextEdit()
        screen.log_text.resize(700, 300)
        screen._parse_log_line = MethodType(screen_type._parse_log_line, screen)
        screen.log_text.show()
        self.app.processEvents()
        return screen

    def test_static_patterns_validate(self):
        self.assertTrue(validate_log_patterns())

    def test_initialization_complete_uses_the_start_banner_in_both_screens(self):
        expected_start = "========== INITIALIZATION START =========="
        expected_complete = "========== INITIALIZATION COMPLETE =========="
        for module in (single_test_interface, full_test_screen):
            with self.subTest(module=module.__name__):
                source = inspect.getsource(module)
                tree = ast.parse(source)
                messages = [
                    node.args[0].value
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "emit"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and "INITIALIZATION " in node.args[0].value
                ]
                self.assertIn(expected_start, messages)
                completions = [m for m in messages if "INITIALIZATION COMPLETE" in m]
                self.assertTrue(completions)
                self.assertTrue(all(m == expected_complete for m in completions))

                screen = self._screen(module.SingleTestScreen if module is single_test_interface
                                      else module.FullTestScreen)
                screen_type = module.SingleTestScreen if module is single_test_interface else module.FullTestScreen
                screen_type.append_log(screen, expected_complete)
                self.assertIn(expected_complete, screen.log_text.toPlainText())
                self.assertIn("#fbc02d", screen.log_text.toHtml())
                screen.log_text.close()

    def test_startup_dmm_psu_scope_and_pass_fail_messages_render_for_both_screens(self):
        messages = (
            "PSU Connected",
            "DMM discovery complete",
            "Oscilloscope Connected",
            "Audio Analyzer Reading: 1.8 Vrms — PASS",
            "Audio Analyzer Reading: 0.0 Vrms — FAIL",
        )
        for screen_type in self.screen_types:
            with self.subTest(screen=screen_type.__name__):
                screen = self._screen(screen_type)
                for message in messages:
                    screen_type.append_log(screen, message)
                rendered = screen.log_text.toPlainText()
                for message in messages:
                    self.assertIn(message.split(" — ")[0], rendered)
                self.assertLess(rendered.index("PSU Connected"), rendered.index("DMM discovery"))
                self.assertLess(rendered.index("DMM discovery"), rendered.index("Oscilloscope"))
                screen.log_text.close()

    def test_units_scientific_notation_and_html_are_plain_text(self):
        screen = self._screen(single_test_interface.SingleTestScreen)
        message = "DMM: 1.25e-3 V, 2.0 mA, <script>PASS</script>"
        single_test_interface.SingleTestScreen.append_log(screen, message)
        self.assertIn(message, screen.log_text.toPlainText())
        self.assertNotIn("<script>", screen.log_text.toHtml())
        self.assertIn("&lt;script&gt;", screen.log_text.toHtml())
        screen.log_text.close()

    def test_malformed_message_falls_back_and_does_not_break_next_message(self):
        for screen_type in self.screen_types:
            with self.subTest(screen=screen_type.__name__):
                screen = self._screen(screen_type)
                original_parser = screen._parse_log_line
                screen._parse_log_line = lambda _message: (_ for _ in ()).throw(ValueError("bad format"))
                screen_type.append_log(screen, "malformed <message> ?*+")
                screen._parse_log_line = original_parser
                screen_type.append_log(screen, "next message: 3.3 V PASS")
                rendered = screen.log_text.toPlainText()
                self.assertIn("malformed <message> ?*+", rendered)
                self.assertIn("next message: 3.3 V ✓ PASS", rendered)
                self.assertLess(rendered.index("malformed"), rendered.index("next message"))
                screen.log_text.close()

    def test_repeated_messages_follow_bottom_but_preserve_manual_scroll(self):
        screen = self._screen(full_test_screen.FullTestScreen)
        for index in range(80):
            full_test_screen.FullTestScreen.append_log(screen, f"log {index}: {index} V")
        scrollbar = screen.log_text.verticalScrollBar()
        self.app.processEvents()
        self.assertEqual(scrollbar.value(), scrollbar.maximum())

        scrollbar.setValue(0)
        full_test_screen.FullTestScreen.append_log(screen, "new message: 4.2 V")
        self.assertEqual(scrollbar.value(), 0)
        self.assertIn("new message: 4.2 V", screen.log_text.toPlainText())
        screen.log_text.close()

    def test_operator_instruction_popup_remains_in_test_sequence(self):
        source = inspect.getsource(single_test_interface.SingleTestScreen._connect_norm_relays)
        self.assertIn("show_popup_signal.emit", source)
        self.assertIn('RESOURCES_DIR / "ds_10_11.jpeg"', source)
        self.assertIn('"yes_no"', source)
        self.assertIn("self.operator_event.wait()", source)


if __name__ == "__main__":
    unittest.main()
