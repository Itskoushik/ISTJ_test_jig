import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PyQt5.QtCore import Qt, QTimer, QRect
from PyQt5.QtGui import QGuiApplication
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QWidget, QScrollArea, QSizePolicy, QMainWindow

from dialogs.calibration_popup import CalibrationPopup
from screens import equipment_self_check_screen as equipment_module
from screens import test_reports_screen as reports_module
from screens.equipment_self_check_screen import EquipmentSelfCheckScreen
from main3 import HALApplication


class CalibrationAndEquipmentReportsNavigationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _assert_centered_on(self, popup, geometry):
        actual = popup.frameGeometry().center()
        expected = geometry.center()
        self.assertLessEqual(abs(actual.x() - expected.x()), 2)
        self.assertLessEqual(abs(actual.y() - expected.y()), 2)

    def _render_color_count(self, image):
        step_x = max(1, image.width() // 32)
        step_y = max(1, image.height() // 24)
        colors = {
            image.pixelColor(x, y).rgba()
            for x in range(0, image.width(), step_x)
            for y in range(0, image.height(), step_y)
        }
        return len(colors)

    def _assert_equipment_uses_previous_layout(self, equipment):
        self.app.processEvents()
        root = equipment.centralWidget()
        self.assertIsNotNone(root)
        self.assertEqual(root.objectName(), "")
        root_layout = root.layout()
        self.assertIsNotNone(root_layout)
        self.assertEqual(root_layout.contentsMargins().left(), 20)
        self.assertEqual(root_layout.contentsMargins().top(), 16)
        self.assertEqual(root_layout.contentsMargins().right(), 20)
        self.assertEqual(root_layout.contentsMargins().bottom(), 16)
        self.assertEqual(root_layout.spacing(), 20)
        self.assertEqual(root_layout.count(), 3)

        header = root_layout.itemAt(0).widget()
        scroll = root_layout.itemAt(1).widget()
        footer_layout = root_layout.itemAt(2).layout()
        self.assertIsNotNone(header)
        self.assertIsNotNone(scroll)
        self.assertIsNotNone(footer_layout)
        self.assertEqual(header.objectName(), "")
        self.assertEqual(scroll.objectName(), "")
        self.assertEqual(header.height(), 70)
        self.assertTrue(scroll.widgetResizable())
        self.assertEqual(scroll.horizontalScrollBarPolicy(), Qt.ScrollBarAsNeeded)
        self.assertEqual(scroll.verticalScrollBarPolicy(), Qt.ScrollBarAsNeeded)
        self.assertIsNotNone(scroll.widget())
        self.assertIsNotNone(scroll.widget().layout())
        cards = scroll.widget().layout().itemAt(0).widget()
        self.assertIsNotNone(cards)
        self.assertEqual(cards.objectName(), "")
        self.assertEqual(footer_layout.count(), 4)
        self.assertEqual(header.width(), scroll.width())
        self.assertEqual(root.size(), equipment.contentsRect().size())

    def test_reports_window_is_built_before_central_navigation_shows_it(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            report_dir = Path(temp_dir)
            (report_dir / "SELF_smoke.pdf").write_bytes(b"%PDF-1.4\n")
            with patch.object(reports_module, "SELF_TEST_REPORTS_DIR", report_dir):
                reports = reports_module.TestReportsScreen(
                    reports_dir=report_dir, mode="self",
                )
                state = SimpleNamespace(
                    current_screen=None, main_window=None,
                    _navigation_in_progress=False, _navigation_screens=set(),
                )
                state._navigate_screen = lambda source, destination: HALApplication._navigate_screen(
                    state, source, destination,
                )
                try:
                    self.assertFalse(reports.isVisible())
                    self.assertIsNotNone(reports.centralWidget())
                    self.assertIsNotNone(reports.centralWidget().layout())
                    self.assertTrue(HALApplication._navigate_screen(state, None, reports))
                    self.assertTrue(reports.isVisible())
                    self.assertTrue(reports.isMaximized())
                finally:
                    reports.close()

    def test_calibration_popup_centers_on_primary_available_geometry_without_parent(self):
        screen = QGuiApplication.primaryScreen()
        self.assertIsNotNone(screen)
        popup = CalibrationPopup(model="N200 - ALH2")
        try:
            self.assertEqual((popup.width(), popup.height()), (700, 550))
            self._assert_centered_on(popup, screen.availableGeometry())
            self.assertTrue(popup.isModal())
            self.assertEqual(popup.ack_btn.text(), "I Acknowledge")
            self.assertTrue(any("Set Station Box Front Panel" in widget.text()
                                for widget in popup.findChildren(QWidget)
                                if hasattr(widget, "text")))
            popup.show()
            self.app.processEvents()
            QTest.keyClick(popup, Qt.Key_Escape)
            self.assertNotEqual(popup.result(), popup.Accepted)
            QTest.keyClick(popup, Qt.Key_Space)
            self.assertEqual(popup.result(), popup.Accepted)
        finally:
            popup.close()

    def test_calibration_popup_exec_path_uses_available_geometry(self):
        screen = QGuiApplication.primaryScreen()
        popup = CalibrationPopup()
        expected = screen.availableGeometry()
        QTimer.singleShot(0, popup.accept)
        try:
            self.assertEqual(popup.exec_(), popup.Accepted)
            self._assert_centered_on(popup, expected)
        finally:
            popup.close()

    def test_calibration_popup_prefers_parent_monitor_geometry(self):
        parent = QWidget()
        parent_monitor_geometry = QRect(1400, 80, 1200, 760)
        parent_monitor = type("Screen", (), {
            "availableGeometry": lambda _self: parent_monitor_geometry,
        })()
        with patch.object(parent, "screen", return_value=parent_monitor):
            popup = CalibrationPopup(parent)
        try:
            self._assert_centered_on(popup, parent_monitor_geometry)
        finally:
            popup.close()
            parent.close()

    def test_reports_back_uses_previous_local_signal_flow_repeatedly(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            report_dir = Path(temp_dir)
            (report_dir / "SELF_smoke.pdf").write_bytes(b"%PDF-1.4\n")
            with patch.object(equipment_module, "SELF_TEST_REPORTS_DIR", report_dir), \
                    patch.object(reports_module, "SELF_TEST_REPORTS_DIR", report_dir), \
                    patch.object(equipment_module, "CalibrationDB") as db_type:
                db_type.return_value.get_all.return_value = {}
                equipment = EquipmentSelfCheckScreen({})
                equipment.setGeometry(40, 50, 1000, 700)
                equipment.showMaximized()
                self.app.processEvents()
                original_state = equipment.windowState()
                original_id = id(equipment)
                self.assertTrue(equipment.isVisible())

                stale_reports = None
                for _ in range(5):
                    EquipmentSelfCheckScreen.on_view_reports(equipment)
                    self.app.processEvents()
                    reports = equipment._self_test_reports_screen
                    self.assertIsNotNone(reports)
                    self.assertTrue(reports.isVisible())
                    self.assertTrue(reports.isMaximized())
                    self.assertFalse(equipment.isVisible())
                    self.assertFalse(hasattr(reports, "_navigation_parent_screen"))
                    self.assertEqual(id(equipment), original_id)

                    with patch.object(equipment, "showNormal", wraps=equipment.showNormal) as normalize_parent, \
                            patch.object(equipment, "raise_", wraps=equipment.raise_) as raise_parent, \
                            patch.object(equipment, "showMaximized", wraps=equipment.showMaximized) as maximize_parent, \
                            patch.object(reports, "close", wraps=reports.close) as close_reports:
                        reports.on_back_clicked()
                        close_reports.assert_called_once_with()
                        normalize_parent.assert_called_once_with()
                        raise_parent.assert_called_once_with()
                        maximize_parent.assert_called_once_with()

                    self.app.processEvents()
                    self.assertTrue(equipment.isVisible())
                    self.assertFalse(reports.isVisible())
                    self.assertEqual(equipment.windowState(), original_state)
                    self.assertIsNone(equipment._self_test_reports_screen)
                    self._assert_equipment_uses_previous_layout(equipment)

                    if stale_reports is not None:
                        # A stale Reports signal must not close the newly opened
                        # Reports instance or replace the active parent.
                        EquipmentSelfCheckScreen.on_view_reports(equipment)
                        self.app.processEvents()
                        current_reports = equipment._self_test_reports_screen
                        stale_reports.return_to_test_selection.emit()
                        self.assertIs(equipment._self_test_reports_screen, current_reports)
                        self.assertTrue(current_reports.isVisible())
                        current_reports.on_back_clicked()
                        self.app.processEvents()
                        self.assertTrue(equipment.isVisible())
                        reports = current_reports

                    stale_reports = reports

                equipment.close()

    def test_application_initial_entry_maximizes_with_previous_equipment_layout(self):
        with patch.object(equipment_module, "CalibrationDB") as db_type:
            db_type.return_value.get_all.return_value = {}
            selection = QMainWindow()
            selection.show()
            self.app.processEvents()
            state = SimpleNamespace(
                current_screen=selection,
                main_window=None,
                _navigation_in_progress=False,
                _navigation_screens={selection},
                _connection_screen=None,
                _active_monitor=None,
                _visited_test_mode=False,
                device_status={},
                _on_equipment_self_check_return=lambda _screen: None,
            )
            HALApplication.show_equipment_self_check(state, source_screen=selection)
            self.app.processEvents()
            equipment = state.current_screen
            try:
                self.assertIsInstance(equipment, EquipmentSelfCheckScreen)
                self.assertTrue(equipment.isMaximized())
                self.assertFalse(selection.isVisible())
                self._assert_equipment_uses_previous_layout(equipment)
            finally:
                equipment.close()
                selection.close()

    def test_hardcoded_rack_2_uses_its_defaults_database_and_report_template(self):
        db = SimpleNamespace(
            conn=SimpleNamespace(close=lambda: None),
            get_all=lambda: {},
            upsert=lambda *_args: None,
        )
        with patch.object(equipment_module, "ACTIVE_RACK", 2), \
                patch.object(equipment_module, "CalibrationDB", return_value=db) as db_type, \
                patch.object(
                    equipment_module, "generate_and_print_calibration_report",
                    return_value=Path("rack2.pdf"),
                ) as generate_report:
            equipment = EquipmentSelfCheckScreen({})
            try:
                self.assertEqual(equipment.active_rack, 2)
                self.assertEqual(
                    Path(db_type.call_args.args[0]).name,
                    "calibration_rack2.db",
                )
                self.assertEqual(
                    equipment.calibration_data["PSU (POWER SUPPLY)"]["last"].isoformat(),
                    "2026-03-19",
                )
                equipment.on_print_calibration_report()
                generate_report.assert_called_once_with(
                    equipment.calibration_data,
                    template_path=equipment_module.EXCEL_TEMPLATE_CALIBRATION,
                )
            finally:
                equipment.close()

    def test_equipment_self_test_defaults_to_rack_1(self):
        self.assertEqual(equipment_module.ACTIVE_RACK, 1)


if __name__ == "__main__":
    unittest.main()
