"""Windows-safe icon resources and stable labels for test-screen controls."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from PyQt5.QtCore import QSize
from PyQt5.QtGui import QIcon
from PyQt5.QtWidgets import QApplication, QWidget, QPushButton

from core.paths import RESOURCES_DIR
from core.ui_icons import load_ui_icon, set_labeled_button_icon


class UiIconReliabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_required_svg_resources_exist_and_load(self):
        names = (
            "back.svg", "start.svg", "abort.svg", "graphs.svg", "logs.svg",
            "unlock.svg", "save.svg", "discard.svg", "warning.svg",
        )
        for name in names:
            with self.subTest(icon=name):
                self.assertTrue((Path(RESOURCES_DIR) / name).is_file())
                icon = load_ui_icon(name)
                self.assertFalse(icon.isNull())
                self.assertFalse(icon.pixmap(32, 32).isNull())

    def test_toolbar_icons_are_white_and_visible_in_disabled_mode(self):
        toolbar_icons = ("unlock.svg", "start.svg", "abort.svg", "graphs.svg", "logs.svg")
        for name in toolbar_icons:
            with self.subTest(icon=name):
                svg = (Path(RESOURCES_DIR) / name).read_text(encoding="utf-8")
                self.assertIn("#FFFFFF", svg)
                icon = load_ui_icon(name)
                self.assertFalse(icon.isNull())
                disabled = icon.pixmap(QSize(18, 18), QIcon.Disabled)
                self.assertFalse(disabled.isNull())
                image = disabled.toImage()
                self.assertGreater(
                    sum(image.pixelColor(x, y).alpha() > 0
                        for x in range(image.width())
                        for y in range(image.height())),
                    0,
                )

    def test_toolbar_layout_preserves_single_graphs_and_removes_full_graphs(self):
        root = Path(__file__).resolve().parents[2]
        single_source = (root / "screens/single_test_interface.py").read_text(encoding="utf-8")
        full_source = (root / "screens/full_test_screen.py").read_text(encoding="utf-8")
        self.assertIn('set_labeled_button_icon(graphs_btn, "graphs.svg", "Graphs")', single_source)
        self.assertIn("def open_graphs_window(self):", single_source)
        self.assertIn('self.open_graphs_window', single_source)
        self.assertNotIn("Graphs", full_source)
        self.assertNotIn("graphs_btn", full_source)
        self.assertNotIn("open_graphs_window", full_source)
        for source in (single_source, full_source):
            with self.subTest(source="Single or Full Test"):
                self.assertIn('set_labeled_button_icon(view_logs_btn, "logs.svg", "View Logs")', source)
                self.assertIn("toolbar_button.setFixedHeight(44)", source)
                self.assertIn("action_layout.setSpacing(12)", source)
                self.assertIn("logs_container_layout.setContentsMargins(16, 14, 16, 14)", source)

    def test_single_and_full_abort_buttons_have_one_icon_and_keep_original_handler(self):
        root = Path(__file__).resolve().parents[2]
        for relative in ("screens/single_test_interface.py", "screens/full_test_screen.py"):
            with self.subTest(screen=relative):
                source = (root / relative).read_text(encoding="utf-8")
                button_start = source.index('self.abort_btn = QPushButton("Abort Test")')
                button_end = source.index("action_layout.addWidget(self.abort_btn)", button_start)
                button_setup = source[button_start:button_end]

                self.assertEqual(
                    button_setup.count('set_labeled_button_icon(self.abort_btn, "abort.svg", "Abort Test")'),
                    1,
                )
                self.assertNotIn(".setIcon(", button_setup)
                self.assertNotIn("? Abort Test", button_setup)
                self.assertNotIn("? Abort Test", button_setup)
                self.assertIn('self.abort_btn = QPushButton("Abort Test")', button_setup)
                self.assertIn("self.abort_btn.clicked.connect(self.abort_test)", button_setup)
                self.assertIn("background-color: #d32f2f;", button_setup)

                button = QPushButton("Abort Test")
                handler = Mock()
                set_labeled_button_icon(button, "abort.svg", "Abort Test")
                button.setStyleSheet(button_setup)
                button.clicked.connect(handler)
                self.assertFalse(button.icon().isNull())
                self.assertEqual(button.property("uiIconAsset"), "abort.svg")
                self.assertEqual(button.text(), "Abort Test")
                self.assertIn("background-color: #d32f2f;", button.styleSheet())
                button.click()
                handler.assert_called_once()

    def test_resource_resolution_is_independent_of_current_directory(self):
        original = Path.cwd()
        try:
            with tempfile.TemporaryDirectory() as directory:
                os.chdir(directory)
                self.assertFalse(load_ui_icon("back.svg").isNull())
                os.chdir(original)
        finally:
            os.chdir(original)

    def test_missing_asset_uses_visible_fallback(self):
        icon = load_ui_icon("not-installed.svg")
        self.assertFalse(icon.isNull())
        self.assertFalse(icon.pixmap(32, 32).isNull())

    def test_button_icon_survives_navigation_and_state_changes(self):
        parent = QWidget()
        button = QPushButton(parent)
        set_labeled_button_icon(button, "back.svg", "Back")
        parent.show()
        self.app.processEvents()
        for enabled in (False, True):
            button.setEnabled(enabled)
            button.setText("Back" if enabled else "Back (paused)")
            parent.hide()
            parent.show()
            self.app.processEvents()
            self.assertFalse(button.icon().isNull())
        parent.close()

    def test_test_screen_sources_have_no_known_utf8_mojibake_markers(self):
        root = Path(__file__).resolve().parents[2]
        marker_strings = (
            "\u00c3\u00b0\u00c5\u00b8",  # common emoji double encoding
            "\u00e2\u20ac\u201d",          # broken em dash
            "\u00e2\u009c\u0093",          # broken check mark
        )
        for relative in (
            "main3.py", "screens/single_test_interface.py",
            "screens/full_test_screen.py", "screens/test_selection_screen.py",
            "screens/equipment_self_check_screen.py",
        ):
            source = (root / relative).read_text(encoding="utf-8")
            for marker in marker_strings:
                self.assertNotIn(marker, source, f"{relative} contains {marker!r}")


if __name__ == "__main__":
    unittest.main()
