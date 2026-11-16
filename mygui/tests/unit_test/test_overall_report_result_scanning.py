"""Regression tests for overall result extraction from generated reports."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

from core import excel_logger


class OverallReportResultScanningTests(unittest.TestCase):
    def _scan(self, values):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.xlsx"
            workbook = Workbook()
            worksheet = workbook.active
            for cell, value in values.items():
                worksheet[cell] = value
            workbook.save(report)
            workbook.close()
            key = excel_logger._report_key(report)
            excel_logger._RESULT_ENTRIES_BY_REPORT[key] = set()
            with patch.object(excel_logger, "get_active_report", return_value=str(report)):
                for cell, value in values.items():
                    if cell not in {"B2", "F112"} and excel_logger._result_status(value):
                        excel_logger.write_excel(cell, value)
                return excel_logger.get_report_test_result()

    def test_fail_outside_test_result_column_does_not_fail_overall_result(self):
        self.assertEqual(self._scan({"B2": "FAIL", "F4": "PASS/FAIL", "F5": "PASS"}), "PASS")

    def test_inspection_text_in_result_column_does_not_fail_overall_result(self):
        self.assertEqual(self._scan({
            "F4": "PASS/FAIL", "F5": "PASS", "F112": "Inspection",
        }), "PASS")

    def test_fail_in_test_result_column_fails_overall_result(self):
        self.assertEqual(self._scan({"F4": "PASS/FAIL", "F5": "FAIL", "B6": "PASS"}), "FAIL")

    def test_result_columns_from_multiple_sections_are_checked(self):
        self.assertEqual(self._scan({
            "F4": "PASS/FAIL", "F5": "PASS",
            "K12": "PASS/FAIL", "K13": " fail ",
        }), "FAIL")

    def test_report_with_only_passing_result_cells_passes_scan(self):
        self.assertEqual(self._scan({
            "F4": "PASS/FAIL", "F5": "PASS",
            "K12": "PASS/FAIL", "K13": "PASS",
        }), "PASS")

    def test_exact_status_matching_ignores_diagnostic_words(self):
        self.assertEqual(self._scan({
            "F4": "PASS/FAIL", "F5": "PASS",
            "F6": "Communication FAIL; recovered after Retry",
            "F7": "Measurement passed successfully",
            "F8": "ERROR: temporary VISA failure, recovered",
        }), "PASS")

    def test_result_matching_trims_whitespace_and_ignores_case(self):
        self.assertEqual(self._scan({
            "F4": "PASS/FAIL", "F5": " pass ", "K4": "PASS/FAIL", "K5": " fail ",
        }), "FAIL")

    def test_error_must_be_an_explicit_result_value(self):
        self.assertEqual(self._scan({
            "F4": "PASS/FAIL", "F5": "ERROR",
        }), "FAIL")

    def test_formula_result_is_not_used_as_a_cached_status(self):
        self.assertEqual(self._scan({
            "F4": "PASS/FAIL", "F5": "=\"PASS\"",
        }), None)

    def test_saved_workbook_read_failure_is_not_reported_as_no_test_result(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.xlsx"
            report.touch()
            with patch.object(excel_logger, "get_active_report", return_value=str(report)), \
                    patch.object(excel_logger, "load_workbook", side_effect=PermissionError("locked")):
                with self.assertRaisesRegex(RuntimeError, "Could not read saved test-result entries"):
                    excel_logger.get_report_test_result()

    def test_single_and_full_test_import_the_same_shared_result_helper(self):
        from screens import full_test_screen, single_test_interface

        self.assertIs(full_test_screen.get_report_test_result, excel_logger.get_report_test_result)
        self.assertIs(single_test_interface.get_report_test_result, excel_logger.get_report_test_result)

    def test_diagnostic_fail_and_retry_text_in_result_column_are_not_test_entries(self):
        self.assertEqual(self._scan({
            "F4": "PASS/FAIL", "F5": "PASS",
            "F112": "Communication FAIL; recovered after Retry",
        }), "PASS")

    def test_explicit_error_result_cell_counts_as_failed_test(self):
        self.assertEqual(self._scan({
            "F4": "PASS/FAIL", "F5": "ERROR",
        }), "FAIL")

    def test_no_saved_test_results_is_incomplete_not_pass(self):
        self.assertIsNone(self._scan({"F4": "PASS/FAIL", "F112": "FAIL"}))


if __name__ == "__main__":
    unittest.main()
