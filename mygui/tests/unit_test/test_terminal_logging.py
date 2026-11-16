import io
import unittest

from core.terminal_logging import safe_print


class Cp1252Console(io.StringIO):
    encoding = "cp1252"

    def write(self, text):
        text.encode(self.encoding)  # model the actual console's strict encoder
        return super().write(text)


class TerminalLoggingTests(unittest.TestCase):
    def test_unsupported_unicode_is_escaped_and_representable_text_is_kept(self):
        output = Cp1252Console()
        safe_print("[ISTJ] ready ✓ →", file=output)
        self.assertEqual(output.getvalue(), "[ISTJ] ready \\u2713 \\u2192\n")

    def test_ascii_diagnostics_remain_unchanged(self):
        output = Cp1252Console()
        safe_print("[APX] generation=3", file=output)
        self.assertEqual(output.getvalue(), "[APX] generation=3\n")


if __name__ == "__main__":
    unittest.main()
