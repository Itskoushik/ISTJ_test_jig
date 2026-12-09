import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PyQt5.QtGui import QImageReader

from core.paths import RESOURCES_DIR
from tests import self_istj


class SelfIstjVisualInspectionTests(unittest.TestCase):
    def _screen(self, response):
        screen = SimpleNamespace(
            _operator_event=threading.Event(),
            last_operator_response=None,
            last_operator_popup_closed=False,
            check_abort=MagicMock(),
            log_signal=SimpleNamespace(emit=MagicMock()),
        )
        emitted = []

        def emit(title, message, image_path):
            emitted.append((title, message, image_path))
            screen.last_operator_response = response
            screen._operator_event.set()

        screen.operator_yesno_signal = SimpleNamespace(emit=emit)
        return screen, emitted

    def test_yes_and_no_keep_title_and_excel_cell_mapping(self):
        for response, passed, expected_value, expected_result in (
            ("YES", True, "YES", "PASS"),
            ("NO", False, "NO", "FAIL"),
        ):
            with self.subTest(response=response):
                screen, emitted = self._screen(response)
                writes = []
                with patch.object(
                    self_istj, "write_self_test_excel",
                    side_effect=lambda cell, value: writes.append((cell, value)),
                ):
                    result = self_istj._visual_inspection_check(
                        screen, "DS1 (COM 1 KEY) LED should illuminate.\n"
                        "Inspection: DS1 (COM 1 KEY) LED should illuminate.",
                        "com1.jpg", 176, 176,
                    )

                self.assertEqual(result, passed)
                self.assertEqual(emitted[0][0], "⚠ Visual Inspection Check")
                self.assertEqual(emitted[0][2], str(RESOURCES_DIR / "com1.jpg"))
                self.assertEqual(writes, [("H176", expected_value), ("I176", expected_result)])

    def test_visual_inspection_uses_requested_images_and_per_indicator_lines(self):
        screen = SimpleNamespace(log_signal=SimpleNamespace(emit=MagicMock()))
        prompts = []

        def capture_popup(_screen, message, image, h_row, i_row):
            prompts.append((message, image, h_row, i_row))
            return True

        def capture_relay_step(_screen, _on, _off, _f_row, _label, message,
                               image, h_row, i_row, **_kwargs):
            prompts.append((message, image, h_row, i_row))
            return True

        with patch.object(self_istj, "_visual_inspection_check", side_effect=capture_popup), \
             patch.object(self_istj, "_visual_relay_step", side_effect=capture_relay_step), \
             patch.object(self_istj, "_psu_channel_on"), \
             patch.object(self_istj, "_psu_ch1_off"), \
             patch.object(self_istj, "_psu_ch2_off"), \
             patch.object(self_istj, "write_self_test_excel"), \
             patch.object(self_istj.time, "sleep"), \
             patch.object(self_istj.STM32RelayController,
                          "send_with_retry_self_test", return_value=True):
            self.assertTrue(self_istj._run_visual_inspection_test(screen))

        expected = [
            ("ISTJ CONTROLLER PWR INDICATOR LED should illuminate.", "ds_16.jpeg", ()),
            ("DS1 (COM 1 KEY)", "com1.jpg", ("• DS9 (LOCAL) LED should illuminate.",)),
            ("DS2 (COM 2 KEY)", "com2.jpg", ("• DS9 (LOCAL) LED should illuminate.",)),
            ("DS3 (COM 3 KEY)", "com3.jpg", ("• DS9 (LOCAL) LED should illuminate.",)),
            ("DS4 (COM 4 KEY)", "com4.jpg", ("• DS9 (LOCAL) LED should illuminate.",)),
            ("DS5 (COM 5 KEY)", "com5.jpg", ("• DS9 (LOCAL) LED should illuminate.",)),
            ("DS6 (COM 6 KEY)", "com6.jpg", ("• DS9 (LOCAL) LED should illuminate.",)),
            ("DS7 (NORM PWR)", "ds7.jpg", ("• DS9 (LOCAL) LED should illuminate.",)),
            ("DS8 (STBY PWR)", "ds8.jpg", ("• DS9 (LOCAL) LED should illuminate.",)),
            ("DS9 (LOCAL)", "ds_09.jpeg", ()),
            (
                "DS10 (+VN) and DS11 (-VN)", "ds91011.jpg",
                ("• DS9 (LOCAL) LED should illuminate.",),
            ),
            (
                "DS12 (+VS) and DS13 (-VS)", "ds91213.jpg",
                ("• DS9 (LOCAL) LED should illuminate.",),
            ),
            ("DS14 (+28V LIGHT)", "ds14.jpg", ("• DS9 (LOCAL) LED should illuminate.",)),
            ("DS15 (REMOTE)", "ds15.jpg", ("• DS9 (LOCAL) LED should extinguish.",)),
        ]
        self.assertEqual(len(prompts), len(expected))
        for (message, image, _h_row, _i_row), (indicator, filename, added_lines) in zip(prompts, expected):
            with self.subTest(indicator=indicator):
                self.assertIn(indicator, message)
                self.assertEqual(image, filename)
                for added_line in added_lines:
                    self.assertIn(added_line, message)

    def test_k101_prompts_and_order_stay_unchanged_with_new_reference_images(self):
        screen = SimpleNamespace(log_signal=SimpleNamespace(emit=MagicMock()))
        prompts = []

        def capture_popup(_screen, message, image, h_row, i_row):
            prompts.append((message, image, h_row, i_row))
            return True

        with patch.object(self_istj, "_visual_inspection_check", side_effect=capture_popup), \
             patch.object(self_istj, "_psu_channel_on"), \
             patch.object(self_istj, "_psu_ch1_off"), \
             patch.object(self_istj.time, "sleep"), \
             patch.object(self_istj.STM32RelayController,
                          "send_with_retry_self_test", return_value=True), \
             patch.object(self_istj, "write_self_test_excel"):
            self.assertTrue(self_istj._run_norm_stby_remote_test(screen))

        self.assertEqual(
            [(message, image) for message, image, _h, _i in prompts],
            [
                (
                    "• NORM PWR: DS10 (+VN) & DS11 (-VN) LEDs should illuminate.\n"
                    "• DS9 (LOCAL) LED should illuminate.",
                    "ds91011.jpg",
                ),
                (
                    "• NORM PWR: DS10 (+VN) & DS11 (-VN) LEDs should extinguish.\n"
                    "• DS9 (LOCAL) LED should extinguish.\n"
                    "• DS15 (REMOTE) LED should illuminate.",
                    "ds15.jpg",
                ),
                (
                    "• STBY PWR: DS12 (+VS) & DS13 (-VS) LEDs should illuminate.\n"
                    "• DS9 (LOCAL) LED should illuminate.",
                    "ds91213.jpg",
                ),
                (
                    "• STBY PWR: DS12 (+VS) & DS13 (-VS) LEDs should extinguish.\n"
                    "• DS9 (LOCAL) LED should extinguish.\n"
                    "• DS15 (REMOTE) LED should illuminate.",
                    "ds15.jpg",
                ),
            ],
        )

    def test_all_visual_inspection_reference_images_are_readable(self):
        filenames = (
            "com1.jpg", "com2.jpg", "com3.jpg", "com4.jpg", "com5.jpg", "com6.jpg",
            "ds7.jpg", "ds8.jpg", "ds_09.jpeg", "ds91011.jpg", "ds91213.jpg",
            "ds14.jpg", "ds15.jpg", "ds_16.jpeg",
        )
        for filename in filenames:
            with self.subTest(filename=filename):
                reader = QImageReader(str(RESOURCES_DIR / filename))
                image = reader.read()
                self.assertFalse(image.isNull(), f"Could not load {filename}: {reader.errorString()}")


if __name__ == "__main__":
    unittest.main()
