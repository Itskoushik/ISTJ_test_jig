from pathlib import Path
import os
import shutil
import sys
from core.paths import APP_DATA_DIR, BUNDLE_DIR, INSTALL_DIR

BASE_DIR = APP_DATA_DIR
BASE_DIR.mkdir(parents=True, exist_ok=True)


def _set_hidden(path: Path) -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x02)
    except Exception:
        pass


DATABASE_DIR = BASE_DIR / "db" / "database"
DATABASE_DIR.mkdir(parents=True, exist_ok=True)
TRUSTED_HASH_PATH = INSTALL_DIR / "db" / "database" / "istj.hash"


def _migrate_legacy_database_files(database_dir, legacy_dirs):
    """Copy user databases while keeping release hash metadata install-local."""
    database_dir = Path(database_dir)
    database_dir.mkdir(parents=True, exist_ok=True)
    for legacy_dir in legacy_dirs:
        legacy_dir = Path(legacy_dir)
        if legacy_dir.resolve() == database_dir.resolve() or not legacy_dir.is_dir():
            continue
        for legacy_file in legacy_dir.iterdir():
            if not legacy_file.is_file() or legacy_file.name.casefold() == "istj.hash":
                continue
            target = database_dir / legacy_file.name
            if target.exists():
                continue
            try:
                shutil.copy2(legacy_file, target)
            except OSError as exc:
                print(f"[PATHS] Legacy database migration skipped {legacy_file}: {exc}")


def _remove_legacy_appdata_hash(database_dir, installed_manifest):
    """Delete the obsolete writable hash only after the install manifest exists."""
    legacy_hash = Path(database_dir) / "istj.hash"
    if not Path(installed_manifest).is_file() or not legacy_hash.exists():
        return
    try:
        legacy_hash.unlink()
    except OSError as exc:
        print(f"[PATHS] Could not remove obsolete AppData hash {legacy_hash}: {exc}")


_migrate_legacy_database_files(DATABASE_DIR, (
    INSTALL_DIR / "db" / "database",
    BUNDLE_DIR / "db" / "database",
))
if getattr(sys, "frozen", False):
    _remove_legacy_appdata_hash(DATABASE_DIR, TRUSTED_HASH_PATH)
_set_hidden(DATABASE_DIR)

TEST_REPORT_OUTPUT_DIR = BASE_DIR / "db" / "test report excel"
TEST_REPORT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
_set_hidden(TEST_REPORT_OUTPUT_DIR)

# Read-only templates always resolve from source or PyInstaller's bundle.
EXCEL_TEMPLATE_ALH1 = BUNDLE_DIR / "db" / "test_report_alh1.xlsx"
EXCEL_TEMPLATE_ALH2 = BUNDLE_DIR / "db" / "test_report_alh2.xlsx"
EXCEL_TEMPLATE_ALH3 = BUNDLE_DIR / "db" / "test_report_alh3.xlsx"
EXCEL_TEMPLATE_ALH4 = BUNDLE_DIR / "db" / "test_report_alh4.xlsx"
EXCEL_TEMPLATE_CALIBRATION = BUNDLE_DIR / "db" / "calibration_self.xlsx"
EXCEL_TEMPLATE_CALIBRATION_RACK1 = BUNDLE_DIR / "db" / "calibration_self_1.xlsx"
EXCEL_TEMPLATE_SELF_TEST = BUNDLE_DIR / "db" / "self_test_template.xlsx"
EXCEL_TEMPLATE_SELF_TEST_RS_ETHER = BUNDLE_DIR / "db" / "self_rs_ether.xlsx"

CALIBRATION_DB_PATH = DATABASE_DIR / "calibration.db"
EMPLOYEE_DB_PATH = DATABASE_DIR / "employee_auth.db"
