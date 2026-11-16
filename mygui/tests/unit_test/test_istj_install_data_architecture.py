"""Mocked checks for ISTJ installed hash and writable-data path ownership."""

import hashlib
import re
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core import paths
from db import db_paths
from dialogs import prereq_check


PROJECT_ROOT = Path(__file__).resolve().parents[2]
INSTALLER_SCRIPT = PROJECT_ROOT.parent / "installer" / "inno_setup.iss"


class IstjInstallDataArchitectureTests(unittest.TestCase):
    def test_runtime_paths_separate_install_manifest_from_appdata(self):
        self.assertEqual(
            db_paths.TRUSTED_HASH_PATH,
            paths.INSTALL_DIR / "db" / "database" / "istj.hash",
        )
        self.assertEqual(
            db_paths.DATABASE_DIR,
            paths.APP_DATA_DIR / "db" / "database",
        )
        self.assertEqual(paths.SESSION_FILE, paths.APP_DATA_DIR / "session.txt")
        self.assertNotEqual(db_paths.TRUSTED_HASH_PATH.parent, db_paths.DATABASE_DIR)

    def test_matching_installed_executable_verifies_case_insensitively(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executable = root / "ISTJ.exe"
            executable.write_bytes(b"approved signed executable fixture")
            prefix = hashlib.sha256(executable.read_bytes()).hexdigest()[:16]
            manifest = root / "db" / "database" / "istj.hash"
            manifest.parent.mkdir(parents=True)
            manifest.write_text(prefix.upper(), encoding="ascii")
            with patch.object(prereq_check.sys, "frozen", True, create=True), \
                    patch.object(prereq_check.sys, "executable", str(executable)), \
                    patch.object(prereq_check, "TRUSTED_HASH_PATH", manifest):
                self.assertTrue(prereq_check.check_istj_integrity())

    def test_mismatching_or_missing_manifest_fails_without_self_trust(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executable = root / "ISTJ.exe"
            executable.write_bytes(b"different executable")
            manifest = root / "db" / "database" / "istj.hash"
            manifest.parent.mkdir(parents=True)
            manifest.write_text("af32cc2d4f210d59", encoding="ascii")
            with patch.object(prereq_check.sys, "frozen", True, create=True), \
                    patch.object(prereq_check.sys, "executable", str(executable)), \
                    patch.object(prereq_check, "TRUSTED_HASH_PATH", manifest):
                self.assertFalse(prereq_check.check_istj_integrity())
                manifest.unlink()
                self.assertFalse(prereq_check.check_istj_integrity())
                self.assertFalse(manifest.exists())

    def test_source_run_does_not_create_manifest_from_python_executable(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "istj.hash"
            with patch.object(prereq_check.sys, "frozen", False, create=True), \
                    patch.object(prereq_check, "TRUSTED_HASH_PATH", manifest):
                self.assertTrue(prereq_check.check_istj_integrity())
            self.assertFalse(manifest.exists())

    def test_legacy_database_migration_skips_hash_and_preserves_existing_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = root / "install" / "db" / "database"
            current = root / "appdata" / "db" / "database"
            legacy.mkdir(parents=True)
            current.mkdir(parents=True)
            (legacy / "istj.hash").write_text("stale-release", encoding="ascii")
            (legacy / "calibration.db").write_bytes(b"legacy-db")
            (current / "calibration.db").write_bytes(b"newer-appdata-db")

            db_paths._migrate_legacy_database_files(current, [legacy])

            self.assertFalse((current / "istj.hash").exists())
            self.assertEqual((current / "calibration.db").read_bytes(), b"newer-appdata-db")

    def test_obsolete_appdata_hash_is_removed_only_when_install_manifest_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            database = root / "appdata" / "db" / "database"
            database.mkdir(parents=True)
            legacy_hash = database / "istj.hash"
            legacy_hash.write_text("old-release", encoding="ascii")
            installed_hash = root / "install" / "db" / "database" / "istj.hash"

            db_paths._remove_legacy_appdata_hash(database, installed_hash)
            self.assertTrue(legacy_hash.exists())

            installed_hash.parent.mkdir(parents=True)
            installed_hash.write_text("af32cc2d4f210d59", encoding="ascii")
            db_paths._remove_legacy_appdata_hash(database, installed_hash)
            self.assertFalse(legacy_hash.exists())

    def test_legacy_reports_copy_to_appdata_without_overwriting_existing_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_reports = root / "install" / "test_reports"
            appdata_reports = root / "appdata" / "test_reports"
            (old_reports / "pdfs").mkdir(parents=True)
            (appdata_reports / "pdfs").mkdir(parents=True)
            (old_reports / "pdfs" / "old.pdf").write_bytes(b"old-report")
            (old_reports / "pdfs" / "kept.pdf").write_bytes(b"legacy-version")
            (appdata_reports / "pdfs" / "kept.pdf").write_bytes(b"current-version")

            paths._copy_legacy_tree(old_reports, appdata_reports)

            self.assertEqual((appdata_reports / "pdfs" / "old.pdf").read_bytes(), b"old-report")
            self.assertEqual(
                (appdata_reports / "pdfs" / "kept.pdf").read_bytes(),
                b"current-version",
            )

    def test_installer_pins_approved_hash_verifies_before_install_manifest_replace(self):
        script = INSTALLER_SCRIPT.read_text(encoding="utf-8")
        approved_hash = re.search(
            r"^\s*ISTJ_HASH_PREFIX\s*=\s*'([0-9a-fA-F]{16})';\s*$",
            script,
            re.MULTILINE,
        )
        self.assertIsNotNone(approved_hash, "Installer must pin a 16-character approved hash prefix")
        self.assertEqual(len(approved_hash.group(1)), 16)
        self.assertRegex(
            script,
            r"SHA256OfFileShort\(ExpandConstant\('{app}\\ISTJ\.exe'\)\)\s*<>\s*ISTJ_HASH_PREFIX",
        )
        self.assertRegex(
            script,
            r"WriteInstalledIstjManifest\(\s*"
            r"ExpandConstant\('{app}\\db\\database\\istj\.hash'\),\s*"
            r"ISTJ_HASH_PREFIX\s*\)",
        )
        verify_at = script.index(
            "SHA256OfFileShort(ExpandConstant('{app}\\ISTJ.exe')) <> ISTJ_HASH_PREFIX"
        )
        publish_at = script.index("WriteInstalledIstjManifest(", verify_at)
        self.assertLess(verify_at, publish_at)
        self.assertIn("TempPath := ManifestPath + '.new'", script)
        self.assertIn("BackupPath := ManifestPath + '.previous'", script)

    def test_uninstaller_preserves_user_data_and_only_removes_hash_metadata(self):
        script = INSTALLER_SCRIPT.read_text(encoding="utf-8")
        uninstall = script.split("[UninstallDelete]", 1)[1].split("; ===", 1)[0]
        self.assertIn(
            'Type: files; Name: "{app}\\db\\database\\istj.hash"', uninstall
        )
        self.assertIn(
            'Type: files; Name: "{localappdata}\\Harvel Systems\\ISTJ\\db\\database\\istj.hash"',
            uninstall,
        )
        for persistent_path in (
            'Name: "{app}\\logs"',
            'Name: "{app}\\test_reports"',
            'Name: "{app}\\app_data"',
            'Name: "{localappdata}\\Harvel Systems\\ISTJ"',
        ):
            self.assertNotIn(persistent_path, uninstall)
        self.assertIn("saved logs, test reports, databases, and historical records will be preserved", script.lower())

    def test_application_output_directories_are_user_data_paths(self):
        self.assertEqual(paths.LOGS_DIR, paths.APP_DATA_DIR / "logs" / "connection logs")
        self.assertEqual(paths.TEST_LOGS_DIR, paths.APP_DATA_DIR / "logs" / "test_logs")
        self.assertEqual(paths.PDF_TEST_REPORTS_DIR, paths.APP_DATA_DIR / "test_reports" / "pdfs")
        self.assertEqual(paths.EXCEL_TEST_REPORTS_DIR, paths.APP_DATA_DIR / "test_reports" / "xl")
        self.assertEqual(paths.SELF_TEST_REPORTS_DIR, paths.APP_DATA_DIR / "test_reports" / "self-test-reports")


if __name__ == "__main__":
    unittest.main()
