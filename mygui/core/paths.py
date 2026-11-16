"""Absolute resource and writable runtime paths for source and frozen builds."""
from pathlib import Path
import os
import sys

if getattr(sys, "frozen", False):
    INSTALL_DIR = Path(sys.executable).resolve().parent
    BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", INSTALL_DIR)).resolve()
    _user_root = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    _default_data_dir = (
        Path(_user_root) / "Harvel Systems" / "ISTJ"
        if _user_root else Path.home() / "AppData" / "Local" / "Harvel Systems" / "ISTJ"
    )
else:
    INSTALL_DIR = Path(__file__).resolve().parent.parent
    BUNDLE_DIR = INSTALL_DIR
    # Keep developer data beside the source checkout, independent of cwd.
    _default_data_dir = INSTALL_DIR / "app_data"
APP_DATA_DIR = Path(os.environ.get("ISTJ_APP_DATA_DIR", _default_data_dir)).resolve()
BASE_DIR = APP_DATA_DIR
RESOURCES_DIR = (BUNDLE_DIR / "resourses").resolve()
BASE_DIR = APP_DATA_DIR
RESOURCES_DIR = (BUNDLE_DIR / "resourses").resolve()


def _copy_legacy_tree(source: Path, destination: Path) -> None:
    """Preserve legacy install-folder user files without overwriting AppData."""
    source = Path(source)
    destination = Path(destination)
    if not source.is_dir() or source.resolve() == destination.resolve():
        return
    for source_file in source.rglob("*"):
        if not source_file.is_file():
            continue
        target = destination / source_file.relative_to(source)
        if target.exists():
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            import shutil
            shutil.copy2(source_file, target)
        except OSError as exc:
            print(f"[PATHS] Legacy data migration skipped {source_file}: {exc}")


def _copy_legacy_file(source: Path, destination: Path) -> None:
    source = Path(source)
    destination = Path(destination)
    if not source.is_file() or destination.exists():
        return
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        import shutil
        shutil.copy2(source, destination)
    except OSError as exc:
        print(f"[PATHS] Legacy data migration skipped {source}: {exc}")


# Older releases wrote some generated output beside the executable. Preserve
# those files in the per-user data tree before the installer removes {app}.
_copy_legacy_tree(INSTALL_DIR / "logs", APP_DATA_DIR / "logs")
_copy_legacy_tree(INSTALL_DIR / "test_reports", APP_DATA_DIR / "test_reports")
_copy_legacy_tree(INSTALL_DIR / "db" / "test report excel", APP_DATA_DIR / "db" / "test report excel")
_copy_legacy_tree(INSTALL_DIR / "app_data", APP_DATA_DIR)
_copy_legacy_file(INSTALL_DIR / "session.txt", APP_DATA_DIR / "session.txt")

LOGS_DIR = BASE_DIR / "logs" / "connection logs"
TEST_LOGS_DIR = BASE_DIR / "logs" / "test_logs"
CALIBRATION_LOGS_DIR = BASE_DIR / "logs" / "calibration_logs"
LOGS_DETAILED_DIR = BASE_DIR / "logs" / "logs_detailed"
LOGS_PDF_DIR = BASE_DIR / "logs" / "logs_pdf"
LOGS_SELF_TEST_DIR = BASE_DIR / "logs" / "logs_self_test"
REPORTS_DIR = BASE_DIR / "test_reports"
CALIBRATION_REPORTS_DIR = REPORTS_DIR / "calibration_reports"
PDF_TEST_REPORTS_DIR = REPORTS_DIR / "pdfs"
SELF_TEST_REPORTS_DIR = REPORTS_DIR / "self-test-reports"
EXCEL_TEST_REPORTS_DIR = REPORTS_DIR / "xl"
EQUIPMENT_CHECK_LOGS_DIR = BASE_DIR / "logs" / "equipment_check_logs"
EXCEL_CALIBRATION_REPORTS_DIR = CALIBRATION_REPORTS_DIR / "xl"
PDF_CALIBRATION_REPORTS_DIR = CALIBRATION_REPORTS_DIR / "pdfs"
SESSION_FILE = BASE_DIR / "session.txt"
APP_DIR = BASE_DIR / "app_data"


def _set_hidden(path: Path) -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x02)
    except Exception:
        pass


for _directory in (
    APP_DATA_DIR, LOGS_DIR, TEST_LOGS_DIR, CALIBRATION_LOGS_DIR,
    EQUIPMENT_CHECK_LOGS_DIR, LOGS_DETAILED_DIR, LOGS_PDF_DIR,
    LOGS_SELF_TEST_DIR, REPORTS_DIR, CALIBRATION_REPORTS_DIR,
    PDF_TEST_REPORTS_DIR, SELF_TEST_REPORTS_DIR, EXCEL_TEST_REPORTS_DIR,
    EXCEL_CALIBRATION_REPORTS_DIR, PDF_CALIBRATION_REPORTS_DIR,
):
    _directory.mkdir(parents=True, exist_ok=True)

_set_hidden(REPORTS_DIR)
_set_hidden(EXCEL_TEST_REPORTS_DIR)
