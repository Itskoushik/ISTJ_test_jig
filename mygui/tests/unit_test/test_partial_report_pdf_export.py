"""Mock-only checks for verified partial-report PDF export paths."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dialogs import test_completion_dialog
from screens import test_reports_screen


class PartialReportPdfExportTests(unittest.TestCase):
    def test_export_uses_configured_absolute_directory_and_creates_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            output_dir = root / "test_reports" / "pdfs"
            other_cwd = root / "unrelated-working-directory"
            other_cwd.mkdir()
            source = root / "ABORT_N200_STBX_SN_FAIL_ABORTED_29102026_1200.xlsx"
            source.write_bytes(b"mock finalized workbook")

            def mock_convert(_converter, xlsx_path, pdf_path):
                self.assertEqual(Path(xlsx_path), source.resolve())
                Path(pdf_path).write_bytes(b"%PDF-1.4 non-empty mock output")

            original_cwd = Path.cwd()
            try:
                os.chdir(other_cwd)
                with patch.object(test_completion_dialog, "PDF_TEST_REPORTS_DIR", output_dir), \
                        patch.object(test_reports_screen, "PDF_TEST_REPORTS_DIR", output_dir), \
                        patch.object(test_completion_dialog.TestCompletionModal,
                                     "_convert_xlsx_to_pdf", mock_convert):
                    pdf_path = test_completion_dialog.export_test_report_pdf(source)
                    discovered_reports = list(
                        test_reports_screen.PDF_TEST_REPORTS_DIR.glob("*.pdf")
                    )
            finally:
                os.chdir(original_cwd)

            self.assertEqual(pdf_path, (output_dir / f"{source.stem}.pdf").resolve())
            self.assertTrue(pdf_path.is_file())
            self.assertGreater(pdf_path.stat().st_size, 0)
            self.assertEqual(list(output_dir.glob("*.pdf")), [pdf_path])

            # The report screen uses the same configured directory and scans PDFs.
            self.assertIs(test_reports_screen.PDF_TEST_REPORTS_DIR,
                          test_completion_dialog.PDF_TEST_REPORTS_DIR)
            self.assertEqual(discovered_reports, [pdf_path])

    def test_export_rejects_missing_source_empty_output_and_existing_pdf(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            output_dir = root / "pdfs"
            source = root / "ABORT_missing.xlsx"

            with patch.object(test_completion_dialog, "PDF_TEST_REPORTS_DIR", output_dir):
                with self.assertRaises(FileNotFoundError):
                    test_completion_dialog.export_test_report_pdf(source)

                source.write_bytes(b"mock workbook")
                with patch.object(test_completion_dialog.TestCompletionModal,
                                  "_convert_xlsx_to_pdf", return_value=None):
                    with self.assertRaisesRegex(RuntimeError, "non-empty file"):
                        test_completion_dialog.export_test_report_pdf(source)

                destination = output_dir / f"{source.stem}.pdf"
                destination.write_bytes(b"previous report")
                with patch.object(test_completion_dialog.TestCompletionModal,
                                  "_convert_xlsx_to_pdf") as convert:
                    with self.assertRaises(FileExistsError):
                        test_completion_dialog.export_test_report_pdf(source)
                convert.assert_not_called()
                self.assertEqual(destination.read_bytes(), b"previous report")


if __name__ == "__main__":
    unittest.main()
