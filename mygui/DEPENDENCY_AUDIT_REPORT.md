# HAL ISTJ Dependency Audit Report

**Audit date:** 18 November 2026  
**Prepared for:** RCMA  
**Repository:** `mygui/` HAL ISTJ Python application  
**Audit type:** Read-only dependency, packaging, licensing and selected security review

## 1. Executive summary

The inspected project venv is identifiable as Python 3.13.0 from `mygui/pyvenv.cfg`. Its installed metadata and `pip freeze` were queried without installing or changing packages. The pre-audit `requirements.txt` contained no declarations. This audit added direct runtime pins in `requirements.txt`, build-tool pins in `requirements-build.txt`, and a detailed inventory in `DEPENDENCY_INVENTORY.md`.

The confirmed direct runtime packages are PyQt5, PyVISA, PySerial, Python.NET, openpyxl, ReportLab, pyqtgraph, Selenium, psutil and conditional Windows pywin32. PyVISA-py is optional/ambiguous: the spec collects it, but the application uses default `pyvisa.ResourceManager()` and the installer README states NI-VISA is required. External APx assemblies, VISA implementations and hardware drivers are not pip dependencies.

Key findings:

- **PyQt5 licensing needs a distribution decision.** Installed PyQt5 metadata identifies GPLv3; Riverbank also offers commercial licensing. Confirm the license path and notices for this proprietary/internal distribution before release.
- **Wrong `serial` distribution is also installed.** `pyserial==3.5` and unrelated `serial==0.0.97` both claim the top-level `serial` import namespace. Import resolution points into the shared `site-packages/serial` directory. Remove the unrelated distribution from the controlled build environment and rebuild; this audit did not uninstall it.
- **Unrelated `visa==1.0.0` is installed** while application source imports `pyvisa`. It is omitted from runtime requirements.
- pandas, matplotlib, mysql-connector-python, PyYAML, requests, WeasyPrint and other packages appear in the environment but no relevant production application import was found. `matplotlib` is imported by `other codes/rey.py`, not the packaged HAL ISTJ entry-point flow. These were not included as ISTJ runtime dependencies.
- PyInstaller 6.17.0 is the installed build tool. `ISTJ.spec` uses onedir `COLLECT`; latest advisory applicability must be rechecked for actual privilege and packaging mode. A full package vulnerability scan was not completed.
- The exact package set of a released executable is **NOT VERIFIED**. A source venv is not proof of the release build environment.

## 2. Scope and method

Inspected `requirements.txt`, `requirements-build` creation, `ISTJ.spec`, launcher and main entry point, `core/`, `devices/`, `screens/`, `workers/`, `dialogs/`, `tests/`, `psu/`, DB modules, `other codes/`, `pyvenv.cfg`, venv package metadata and `pip freeze`, installer README, prerequisites, existing audit documents and test README. Import roots were inventoried with Python AST across 200 readable project Python files; inaccessible temporary pytest folder entries were skipped. Dynamic/local imports and PyInstaller hidden imports were checked separately.

Commands/evidence used: project venv `python -m pip freeze`; `importlib.metadata` distribution version, license, dependency and package-to-import mapping; `python -m pip check`; AST source import analysis; spec/installer review; selected official package and GitHub advisory pages. No source package code was installed or upgraded. No application tests, builds, VISA calls, serial calls or hardware operations were performed.

## 3. Project/environment identification

| Item | Finding |
|---|---|
| Venv | `mygui/` (`pyvenv.cfg` and `Scripts/python.exe`) |
| Python | 3.13.0 in `pyvenv.cfg` |
| Package declaration baseline | Existing `requirements.txt` was blank |
| Build tool in inspected venv | PyInstaller 6.17.0; hooks-contrib 2025.10 |
| Installer version clue | Installer README describes ISTJ installer 1.0.1; not proof of current executable build inputs |
| Deployed package versions/SBOM | NOT VERIFIED |
| `pip check` | “No broken requirements found.” This checks installed metadata consistency only, not source imports, security, build output or hardware. |

## 4. Requirements files produced

- `requirements.txt` pins direct packages to versions observed in the source venv. It does not claim the frozen executable used them.
- `requirements-lock.txt` pins the selected Windows runtime closure (direct plus selected transitives) to the same venv versions.
- `requirements-build.txt` separates PyInstaller and hook-contrib build dependencies.
- PyVISA-py is documented in a comment as optional; it remains commented because the code does not explicitly select the `@py` backend and installer instructions require NI-VISA.
- Standard-library modules, external drivers, DLLs, unused environment packages and the unrelated `serial`/`visa` distributions are excluded.

Direct runtime pins:

```text
PyQt5==5.15.11
PyVISA==1.16.2
pyserial==3.5
pythonnet==3.0.5
openpyxl==3.1.5
reportlab==4.4.7
pyqtgraph==0.14.0
selenium==4.45.0
psutil==7.2.2
pywin32==311; sys_platform == "win32"
```

Build pins: `PyInstaller==6.17.0`, `pyinstaller-hooks-contrib==2025.10`.

Direct package dependency relationships are documented in `DEPENDENCY_INVENTORY.md`; transitive packages appear only in the resolved `requirements-lock.txt`, not as direct requirements. The lock has version pins but no hashes. For artifact-level reproducibility, regenerate and review a hash-locked closure from the approved clean release environment after resolving the conflicting `serial` distribution.

## 5. Standard-library inventory

The source uses standard-library roots including `argparse`, `ast`, `atexit`, `builtins`, `collections`, `contextlib`, `ctypes`, `dataclasses`, `datetime`, `enum`, `faulthandler`, `fnmatch`, `functools`, `glob`, `hashlib`, `html`, `importlib`, `inspect`, `io`, `itertools`, `json`, `logging`, `math`, `numbers`, `os`, `pathlib`, `platform`, `queue`, `re`, `shutil`, `site`, `socket`, `sqlite3`, `subprocess`, `sys`, `sysconfig`, `tempfile`, `threading`, `time`, `traceback`, `types`, `typing`, `unittest`, `uuid`, `warnings`, `weakref`, `webbrowser`, `winreg` and `zipfile`. `winreg` is Windows-only. `pythoncom`, `win32com` and `win32*` are pywin32 imports, not standard library. Full list and package associations are in `DEPENDENCY_INVENTORY.md`.

## 6. Source-to-dependency traceability

| Dependency | Evidence in project |
|---|---|
| PyQt5 | Widespread widgets/events in `main3.py`, all GUI screens/dialogs, QThread workers, signal definitions. |
| PyVISA | `devices/dmm.py`, `devices/oscilloscope_connection.py`, `devices/power_supply.py`, `devices/visa_auto_detector.py`, `core/dmm_discovery.py`, `core/dmm_reader.py`, PSU modules and screens. |
| PySerial | `core/stm32_commands.py`, `devices/microcontroller.py`, `devices/device_listeners.py`, device-monitor and serial self-tests. |
| Python.NET | `devices/apx_analyzer.py`: `import clr`, dynamic discovery of APx API folder, `clr.AddReference`, `AudioPrecision.API` import. `core/tuning_workflow.py` also accesses API enum/types. |
| openpyxl | `core/excel_logger.py`, `tests/self_ethernet.py` report path. XLSX templates under `db/`. |
| ReportLab | `core/logger.py`, `screens/equipment_self_check_screen.py` PDF generation. |
| pyqtgraph | `dialogs/graphs_dialog.py`, optional graph dialogs. |
| Selenium / psutil | `tests/self_ethernet.py` browser/system checks. |
| pywin32 | Conditional imports in `core/excel_logger.py`, `core/calibration_report.py`, `dialogs/test_completion_dialog.py` for Excel COM PDF export. |

## 7. Version and dependency analysis

Exact installed direct versions and license metadata are in `DEPENDENCY_INVENTORY.md`. Important transitive relationships verified from installed metadata include PyQt5 → `PyQt5-Qt5` and `PyQt5_sip`; pythonnet → clr_loader → cffi → pycparser; openpyxl → et_xmlfile; ReportLab → Pillow/charset-normalizer; pyqtgraph → NumPy/colorama; Selenium → Trio, trio-websocket, urllib3, websocket-client, certifi, typing_extensions and associated transitive modules. These are not separately imported application APIs.

The venv also contains dozens of extra packages supporting other scripts, historical tools, GUI/report experiments or test tooling. `pip freeze` is therefore not suitable as a clean runtime requirements file. The inventory calls out notable unrelated candidates; do not mass-uninstall them without checking scripts outside the application path.

## 8. PyInstaller/package analysis

The spec is an onedir build (`EXE` plus `COLLECT`) from `launcher.py`. It gathers application modules in `hiddenimports`, embeds XLSX database templates and resource assets, collects `pythonnet` and `clr_loader` data/binaries/modules, and collects PyVISA plus PyVISA-py modules/data. PyQt5 and openpyxl have source imports and are expected to be found by Analysis/package hooks; absence of explicit collect-all does not alone indicate a defect. ReportLab and pyqtgraph static/local imports should likewise be analyzed, but the frozen features were not run.

External APx DLLs are not collected and are looked up under installed APx folders. VISA backend and instrument USB drivers are external station configuration. Selenium requires a compatible browser/driver or Selenium Manager operation. pywin32 COM export requires installed Excel; LibreOffice is documented fallback. PyInstaller spec includes explicit Selenium/psutil/serial hidden imports, while those workflows are conditional at runtime.

Potential checks, not confirmed defects: clean-venv package collection for `pythonnet`/CLR host runtime; APx external API discovery and vendor version; Qt platform plugins; ReportLab fonts/native acceleration; COM and LibreOffice PDF paths; Selenium Manager/browser network restrictions; actual pyvisa backend. No `.spec` modification was made because the inspected source alone does not justify a definitive packaging edit.

## 9. Conflicts, missing/unused dependencies and recommendations

| Finding | Evidence | Recommendation |
|---|---|---|
| `serial==0.0.97` conflicts with PySerial import namespace | Both distributions map to `serial`; import spec points to shared `site-packages/serial`; `packages_distributions()` reports both. | Remove unrelated `serial` from approved build venv and verify that `import serial` resolves solely to `pyserial`; rebuild frozen app. It is excluded from new requirements. |
| Unrelated `visa==1.0.0` installed | Application imports `pyvisa`, not the separate `visa` distribution. | Exclude from controlled environment unless another maintained tool needs it. |
| Blank requirements declaration | Existing file contained no entries. | Direct runtime and build dependencies now separately pinned. |
| Backend ambiguity | Spec packages `pyvisa_py`; source does not specify `@py`; installer requires NI-VISA. | Record actual backend on station. Configure optional PyVISA-py explicitly only if NI-VISA is not the intended backend. |
| Extra installed dependencies | `pandas`, `matplotlib`, MySQL connector, PyYAML, requests, WeasyPrint and several tools installed; no production import found in reviewed HAL path. `other codes/rey.py` imports matplotlib. | Do not put in ISTJ runtime requirements; preserve if separately needed by `other codes` or report tooling. |
| No deployed SBOM or build log | Repository inspection found source/spec but no release package lock tied to binary. | Capture requirements lock, pip freeze, Python version, spec hash, build log and artifact hash for each release. |
| PyQt5 license | PyQt5 metadata says GPLv3, with commercial licensing offered upstream. | Obtain legal/release approval of license path before proprietary redistribution. |
| Security review not comprehensive | Selected public advisories consulted; no full dependency scanner run. | Scan exact locked closure and frozen artifact in release CI; retain report/SBOM. |

No necessary `.spec` edit was identified from static evidence alone. Validate with a clean build and feature smoke test before changing packaging configuration.

## 10. External software and hardware prerequisites

Pip does not install these dependencies:

- NI-VISA Runtime: installer README says required for discovery; exact station version TBD.
- TekVISA / OpenChoice Desktop: prerequisite materials for Tektronix scope; version TBD.
- Audio Precision APx500 application and installed API assemblies `AudioPrecision.API2.dll` and `AudioPrecision.API.dll`; versions TBD.
- Rigol/Tek USB/VISA device drivers and Silicon Labs CP210x VCP driver; versions TBD.
- LibreOffice PDF conversion fallback; Microsoft Excel/Office is conditional for COM export.
- Windows CLR and Microsoft VC++ runtime as required by built extensions/deployment image.

## 11. Licensing and security status

Package license metadata and project links are in `DEPENDENCY_INVENTORY.md`. PyQt5 is the primary open compliance item because installed metadata is GPLv3 while commercial licensing is available; the exact proprietary redistribution arrangement is not evidenced. No claim of RCMA approval or defence/security certification is made.

Selected PyInstaller advisories checked:

- CVE-2023-49797 / GHSA-9w2p-rh8c-v9g5 affects `<5.13.1`; installed 6.17.0 is outside range.
- CVE-2025-59042 / GHSA-p2xp-xx3r-mffc affects `<6.0.0`; installed 6.17.0 is outside range.
- GHSA-9fxf-4qw3-ghmr was published in August 2026 and lists versions `<6.22.1`; advisory details limit the recent 6.10+ vector to onefile mode. ISTJ spec is onedir. Recheck exact build mode/privilege before release.

For other direct/transitive dependencies, security review is **NOT PERFORMED as a complete version-by-version assessment**. Public OSV/project advisory data were consulted selectively; absence of a finding in this limited review is not evidence of safety. The exact deployed package closure is also unknown.

## 12. Audit completion and limitations

This work was read-only with respect to existing environments: no package installation, upgrade, removal, test execution, build, or hardware connection occurred. New/updated files are documentation and requirements declarations only. `pip check` found no broken installed requirements, but the separate `serial` namespace ownership collision remains a substantive environment concern that metadata consistency does not detect. Final release requirements should be confirmed in a clean, approved build venv and tied to the distributed executable with an SBOM and hash.
