from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REPORT_DIR = Path(
    os.environ.get(
        "ISTJ_REPORT_DIR",
        Path(os.environ["LOCALAPPDATA"])
        / "Harvel Systems"
        / "ISTJ"
        / "test_reports"
        / "unit_test_reports",
    )
).expanduser().resolve()


def main() -> int:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    started = datetime.now().astimezone()
    stamp = started.strftime("%Y-%m-%d_%H%M%S")
    base = f"ISTJ_Unit_Test_Report_{stamp}"
    run_stamp = started.strftime("%Y%m%d_%H%M%S")
    junit_path = REPORT_DIR / f"{base}.junit.xml"
    log_path = REPORT_DIR / f"{base}.execution.log"
    temp_path = ROOT / "_pytest_report_temp" / f"run_{run_stamp}"
    command = [
        sys.executable,
        "-X",
        "utf8",
        "-W",
        "default",
        "-m",
        "pytest",
        "-vv",
        "tests",
        f"--basetemp={temp_path}",
        f"--junitxml={junit_path}",
    ]
    printable_command = subprocess.list2cmdline(command)
    timer = time.perf_counter()
    result = subprocess.run(
        command,
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    elapsed = time.perf_counter() - timer
    finished = datetime.now().astimezone()
    log_text = (
        f"RUN_STARTED={started.isoformat()}\n"
        f"COMMAND={printable_command}\n\n"
        f"{result.stdout}\n{result.stderr}\n"
        f"RUN_FINISHED={finished.isoformat()}\n"
        f"WALL_SECONDS={elapsed:.3f}\n"
        f"PYTEST_EXIT_CODE={result.returncode}\n"
    )
    log_path.write_text(log_text, encoding="utf-8")
    print(f"Pytest finished with exit code {result.returncode}; elapsed {elapsed:.2f}s")

    env = os.environ.copy()
    env["ISTJ_REPORT_BASE"] = base
    env["ISTJ_REPORT_DIR"] = str(REPORT_DIR)
    report = subprocess.run(
        [sys.executable, str(ROOT / "_fresh_pytest_reports" / "generate_report.py")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if report.stdout:
        print(report.stdout, end="")
    if report.stderr:
        print(report.stderr, file=sys.stderr, end="")
    if report.returncode:
        return report.returncode
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
