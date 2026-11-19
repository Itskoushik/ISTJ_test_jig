# HAL ISTJ Third-Party Dependency Inventory

**Prepared for:** RCMA technical review  
**Audit date:** 18 November 2026  
**Repository scope:** `mygui/` application, source tests, PyInstaller specification, installer/prerequisite files and the local `mygui` virtual environment.  
**Evidence:** Static source/import inspection, installed distribution metadata, `pip freeze`, project packaging files and official project/security pages. No packages were installed, upgraded, removed, or executed for this audit.

## 1. Version provenance and limitations

The inspected environment is `mygui/`, whose `pyvenv.cfg` identifies Python **3.13.0** and the venv creation command. Its installed versions below come from `mygui/Scripts/python.exe -m pip freeze` and `importlib.metadata`. The existing `requirements.txt` had no declarations before this audit. The project spec is for a PyInstaller onedir build, but no build log or dependency manifest ties this environment to a specific shipped executable. Therefore:

| Version category | Finding |
|---|---|
| Declared before audit | No package pins present in `requirements.txt`. |
| Inspected build/development environment | Python 3.13.0, venv at `mygui/`; installed package versions recorded below. PyInstaller 6.17.0. |
| Deployed executable environment | NOT VERIFIED. Installer documentation names ISTJ installer v1.0.1, but provides no Python package SBOM or build-environment lockfile. |
| Physical station software versions | NOT VERIFIED, except installer README requirements/prerequisite names. |

Pinned files created by this audit:

- `requirements.txt`: direct application runtime dependencies, with observed versions.
- `requirements-lock.txt`: resolved runtime closure pinned to observed versions for the Windows x64/Python 3.13.0 venv.
- `requirements-build.txt`: PyInstaller and hook-contrib versions observed in the venv.

The pins are a source-environment baseline. They do not assert that the deployed executable was built with these versions. Transitive packages are not promoted to direct requirements; their observed versions and parent relationships are documented below and the resolved closure is in `requirements-lock.txt`.

## 2. Classification summary

| Class | Included items |
|---|---|
| Standard library | Modules listed in §3. Excluded from pip requirements. |
| Direct third-party runtime | PyQt5, PyVISA, PySerial, Python.NET, openpyxl, ReportLab, pyqtgraph, Selenium, psutil; pywin32 as Windows-only Excel COM fallback. |
| Optional runtime backend | PyVISA-py is in the spec/environment but is not selected explicitly by current `ResourceManager()` calls; NI-VISA is named by installer instructions. |
| Transitive runtime | Qt5/SIP, clr_loader/cffi, workbook/PDF/plotting/browser support packages listed in §5. |
| Build-time | PyInstaller and pyinstaller-hooks-contrib plus their build-tool dependencies. |
| External vendor software | NI-VISA/TekVISA, APx500 software and API DLLs, device drivers, LibreOffice, Excel/Office where COM export is used, and VC++ runtime. |

## 3. Python standard library

The following standard-library import roots were found in project Python files (some are used only in a particular workflow, Windows path, diagnostic, or test):

`__future__`, `argparse`, `ast`, `atexit`, `builtins`, `collections`, `contextlib`, `ctypes`, `dataclasses`, `datetime`, `enum`, `faulthandler`, `fnmatch`, `functools`, `glob`, `hashlib`, `html`, `importlib`, `inspect`, `io`, `itertools`, `json`, `logging`, `math`, `numbers`, `os`, `pathlib`, `platform`, `queue`, `re`, `shutil`, `site`, `socket`, `sqlite3`, `subprocess`, `sys`, `sysconfig`, `tempfile`, `threading`, `time`, `traceback`, `types`, `typing`, `unittest`, `uuid`, `warnings`, `weakref`, `webbrowser`, `winreg` (Windows), and `zipfile`.

These are Python-runtime modules and must not appear in requirements files. `pythoncom`, `win32com`, and the `win32*` modules are **not** standard library; they are provided by pywin32.

## 4. Direct third-party runtime dependencies

Version is the package installed in the inspected venv. “Security review” is a limited public advisory lookup, not a complete security certification or proof of absence of vulnerabilities. “PyInstaller” states spec/source evidence; the final frozen executable contents remain build-artifact TBD.

| Package (distribution) | Import name | Version | License (metadata) | Purpose / actual ISTJ usage and association | Direct relationship / runtime | PyInstaller handling | Security / verification |
|---|---|---:|---|---|---|---|---|
| [PyQt5](https://pypi.org/project/PyQt5/) | `PyQt5` | 5.15.11 | GPL-3.0 (PyPI metadata; Qt bundled subset has separate LGPL terms) | Widgets, events, QThread and signal/slot coordination across `main3.py`, screens, dialogs, workers and device modules. GUI/hardware workflow. | Direct; required | Static imports analyzed; Qt binding/Qt binary dependencies normally handled by package hooks. Exact frozen collection not verified. | License needs redistribution review; see §9. Version/import verified. |
| [PyVISA](https://github.com/pyvisa/pyvisa) | `pyvisa` | 1.16.2 | MIT | ResourceManager, VISA discovery, instrument handles and SCPI `write`/`query` in `devices/`, `core/dmm_reader.py`, `psu/`, screens. DMM/PSU/scope. | Direct; required | Static imports and `pyvisa` hidden imports; spec enumerates PyVISA modules. | No complete advisory scan; source/version verified. |
| [PySerial](https://github.com/pyserial/pyserial) | `serial` | 3.5 | BSD | COM enumeration, serial setup, reads/writes and ISTJ CRC-framed relay/SYNC protocol in `core/stm32_commands.py`, `devices/microcontroller.py`, listeners and RS232/RS422 tests. | Direct; required for controller and self-tests | `serial`, `serial.tools.list_ports`, Windows modules in hidden imports. | Import namespace conflict in environment with `serial` distribution 0.0.97; resolve environment and rebuild. |
| [pythonnet](https://github.com/pythonnet/pythonnet) | `clr` | 3.0.5 | MIT | .NET interoperability in `devices/apx_analyzer.py`; loads Audio Precision API assemblies through `clr.AddReference`, then imports `AudioPrecision.API`. APx. | Direct; required for APx operations | `collect_all('pythonnet')`; `clr` hidden import; also collects `clr_loader`. | Source/version verified; vendor API behavior not independently tested here. |
| [openpyxl](https://foss.heptapod.net/openpyxl/openpyxl) | `openpyxl` | 3.1.5 | MIT | Reads Excel templates and writes test/equipment results, styles and report data in `core/excel_logger.py` and tests. Reporting. | Direct; required for workbook reporting | Static imports through `core.excel_logger`; no explicit collect needed by spec based on static analysis. XLSX template data separately included from `db/*.xlsx`. | Source/version verified. |
| [ReportLab](https://www.reportlab.com/dev/docs/) | `reportlab` | 4.4.7 | BSD (exact SPDX identifier not stated in package metadata) | PDF logs and calibration/equipment reports in `core/logger.py`, `screens/equipment_self_check_screen.py`. Reporting. | Direct; required for in-app PDF creation | Static imports should be analyzed; no explicit collect-all in spec. Native/optional modules require frozen smoke test. | Source/version verified; licence identifier partially verified. |
| [pyqtgraph](https://github.com/pyqtgraph/pyqtgraph) | `pyqtgraph` | 0.14.0 | MIT | Optional interactive plots in `dialogs/graphs_dialog.py` (local imports guarded by availability). GUI/report visualization. | Direct; conditional on graph feature | Graph dialog is in hidden imports; its local import is still source-visible to analysis. No separate collect-all. | Source/version verified; feature/build artifact smoke test absent. |
| [Selenium](https://github.com/SeleniumHQ/selenium) | `selenium` | 4.45.0 | Apache-2.0 | `tests/self_ethernet.py` uses Edge WebDriver, waits and browser checks for Ethernet self-test. | Direct; conditional on Ethernet self-test | Edge Selenium modules are explicit hidden imports; other modules also statically imported in test. Browser/driver external. | Version/license metadata verified; advisory review limited. |
| [psutil](https://github.com/giampaolo/psutil) | `psutil` | 7.2.2 | BSD-3-Clause | `tests/self_ethernet.py` gathers process/network/system evidence during Ethernet self-test. | Direct; conditional on Ethernet self-test | Explicit hidden import; Windows native extension collected by hook/analysis. | Version/license metadata verified; advisory review limited. |
| [pywin32](https://github.com/mhammond/pywin32) | `pythoncom`, `win32com.client` | 311 | PSF License (metadata) | Excel COM export fallback in `core/excel_logger.py`, `core/calibration_report.py`, `dialogs/test_completion_dialog.py`; Windows only. | Direct; conditional fallback when Excel COM is available | Not a named collect-all. COM imports are source-visible in local try blocks; validate frozen Excel-export path. | Version/import verified; depends on external Microsoft Excel/Office installation for that route. |

Official sources and license metadata links are provided in §10. Versions do not imply deployment identity.

## 5. Transitive runtime dependencies observed

These packages support direct packages above and are installed in the venv. They are not application-authored direct imports and are not separately listed in `requirements.txt` unless independently imported/used. Exact environment versions are recorded for traceability.

| Distribution | Installed version | Parent relationship in installed metadata | License status from metadata | Runtime / package handling |
|---|---:|---|---|---|
| PyQt5-Qt5 | 5.15.2 | Required by PyQt5 (`>=5.15.2,<5.16.0`) | LGPL v3 | Qt runtime binaries; PyQt5 wheel dependency / frozen Qt hooks. |
| PyQt5_sip | 12.17.2 | Required by PyQt5 (`>=12.15,<13`) | BSD-2-Clause | PyQt binding runtime; PyQt5 wheel dependency. |
| typing_extensions | 4.15.0 | PyVISA/pythonnet dependency | NOT separately verified in this report | Small Python compatibility/runtime helpers. |
| clr_loader | 0.2.9 | Required by pythonnet (`>=0.2.7,<0.3`) | MIT | .NET runtime selection/hosting; explicitly collected with `collect_all`. |
| cffi | 2.0.0 | clr_loader metadata requires on Python >=3.8 | MIT | Native interface for runtime hosting; binaries included by package/hook. |
| pycparser | 2.2 | cffi dependency | NOT VERIFIED here | C declaration parser used by cffi. |
| et_xmlfile | 2.0.0 | openpyxl dependency | NOT VERIFIED here | XML writing support for XLSX. |
| pillow | 12.0.0 | ReportLab and Matplotlib/graph environment dependency | HPND/PIL license family; exact SPDX not established here | Imaging support; ReportLab requirement. |
| charset-normalizer | 3.4.4 | ReportLab/Selenium network stack dependency | MIT | Character encoding support. |
| numpy | 2.3.5 | pyqtgraph dependency (`>=1.25.0`); also used by other installed packages | BSD-3-Clause | Numeric array support required by pyqtgraph. |
| colorama | 0.4.6 | pyqtgraph dependency | BSD-3-Clause | Terminal color support. |
| certifi | 2026.6.17 | Selenium dependency | MPL-2.0 | CA bundle for WebDriver HTTP connections. |
| trio | 0.33.0 | Selenium async/network dependency | MIT | Async I/O support. |
| trio-websocket | 0.12.2 | Selenium dependency | MIT | WebSocket support. |
| urllib3 | 2.7.0 | Selenium dependency | MIT | HTTP client transport. |
| websocket-client | 1.9.0 | Selenium dependency | Apache-2.0 | WebSocket client. |
| attrs | 26.1.0 | Selenium/Trio dependency | MIT | Attribute/data-class support. |
| outcome | 1.3.0.post0 | Trio dependency | MIT | Async outcome values. |
| sniffio | 1.3.1 | Trio dependency | MIT | Async library detection. |
| sortedcontainers | 2.4.0 | Trio dependency | Apache-2.0 | Sorted collection implementation. |
| h11 | 0.16.0 | WebSocket/HTTP dependency | MIT | HTTP/1.1 protocol support. |
| wsproto | 1.3.2 | Trio WebSocket dependency | MIT | WebSocket protocol implementation. |
| PySocks | 1.7.1 | urllib3 optional socks extra installed | BSD-3-Clause | SOCKS proxy support, not shown as used by ISTJ directly. |
| idna | 3.11 | Selenium network dependency | BSD-3-Clause | Internationalized domain handling. |
| python-dateutil | 2.9.0.post0 | Present in venv; no confirmed direct ISTJ import | Apache-2.0 / BSD dual | Not established as needed by selected runtime set. |
| six | 1.17.0 | Installed with other tooling; no direct ISTJ call found | MIT | No direct source use established. |

The installed environment contains additional distributions not established as ISTJ runtime/build dependencies, including pandas, matplotlib, mysql-connector-python, PyYAML, requests, WeasyPrint, MySQL/ADODB helpers, pytest and related test tooling. They are not in the new runtime requirements. Some transitive dependencies shown above may also be shared with those packages; do not remove from an existing environment until the actual application/build closure is validated.

## 6. Build-time and packaging dependencies

| Package | Import/distribution | Installed version | License metadata | Usage and relationship | Spec handling |
|---|---|---:|---|---|---|
| PyInstaller | `PyInstaller` | 6.17.0 | GPLv2-or-later with special exception (metadata); exception permits use to build non-free programs under its terms | Build-time freezer; imported by `ISTJ.spec`, not an application runtime import. | `Analysis`, `PYZ`, `EXE`, `COLLECT`; onedir layout. |
| pyinstaller-hooks-contrib | distribution | 2025.10 | Apache-2.0 and GPLv2 classifiers (metadata ambiguous/multiple notices) | PyInstaller hook collection dependency. | Installed alongside PyInstaller. |
| altgraph | distribution | 0.17.5 | MIT | PyInstaller dependency. | Indirect build dependency. |
| packaging | distribution | 25.0 | Apache-2.0 / BSD-2-Clause | Build version/specifier utilities. | PyInstaller dependency. |
| pefile | distribution | 2024.8.26 | MIT | Windows PE analysis dependency. | PyInstaller Windows build dependency. |
| pywin32-ctypes | distribution | 0.2.3 | BSD-3-Clause | Windows API access for freezer. | PyInstaller Windows build dependency. |
| setuptools | distribution | 80.9.0 | MIT | Build metadata/packaging support. | PyInstaller dependency. |

Other installed build/test tools include pytest 9.0.2, pluggy 1.6.0 and iniconfig 2.3.0. These are not application runtime requirements and no separate `requirements-dev.txt` is created because test/build roles are already separable with the files above and the project's unit-test README gives invocation guidance.

## 7. External vendor software, DLLs and drivers

These are not pip requirements and must be provisioned/verified by the Windows station image or installer:

| External item | Source evidence / role | Runtime status and verification |
|---|---|---|
| NI-VISA Runtime | Installer README says NI-VISA must be installed before first use; PyVISA default `ResourceManager()` uses configured VISA backend. | Required station component according to README; exact installed version NOT VERIFIED. |
| TekVISA / OpenChoice Desktop | `prereqs/Tektronix` files; installer README; scope connection uses Tektronix VISA resources. | Vendor prerequisite, not pip package; version NOT VERIFIED. |
| Audio Precision APx500 software | Installer README optional prerequisite; `devices/apx_analyzer.py` searches installation roots and registered paths. | Required for APx operation; exact version NOT VERIFIED. |
| `AudioPrecision.API2.dll`, `AudioPrecision.API.dll` | Explicit `clr.AddReference` of installed APx API assemblies from APx `API` directory. | External .NET assemblies; not bundled by ISTJ spec; exact assembly version/hash NOT VERIFIED. |
| Instrument USB drivers | Rigol/Tek instrument VISA/USB support. | Exact packages/versions NOT VERIFIED. |
| Silicon Labs CP210x VCP | `prereqs/cp210x` license/release notes; installer README says optional driver; COM serial path. | External driver; exact installed version NOT VERIFIED. |
| LibreOffice | Installer README says required for Excel/PDF report generation fallback. | External executable; version NOT VERIFIED. |
| Microsoft Excel/Office | pywin32 COM export fallback via `Excel.Application`. | Conditional external software; version NOT VERIFIED. LibreOffice fallback exists. |
| Microsoft Visual C++ Redistributable | Installer README calls it a troubleshooting prerequisite for application startup. | Exact version/target state NOT VERIFIED. |
| Windows COM/.NET runtime | Needed by Windows-specific APx/Python.NET interop and Win32 notifications. | Runtime configuration/architecture NOT VERIFIED. |

## 8. PyInstaller specification analysis

`ISTJ.spec` builds from `launcher.py`; includes XLSX files under `db/` and `resourses/`; collects Python.NET and clr_loader data/binaries/hidden imports; adds PyVISA modules and PyVISA-py submodules/data; and lists numerous application modules and third-party module roots as hidden imports.

| Spec mechanism | Finding |
|---|---|
| `collect_all('pythonnet')` | Appropriate to inspect for .NET host/native files. It adds pythonnet data, binaries and hidden imports. It does not include vendor Audio Precision DLLs; source intentionally resolves them externally from installed APx software. |
| `collect_all('clr_loader')` | Collects CLR host implementation resources/binaries. Exact frozen .NET runtime behavior still requires target Windows build smoke tests. |
| `collect_submodules('pyvisa_py', filter=...)` + `collect_data_files('pyvisa_py')` | Collects the optional pure-Python VISA backend and its package data; testsuite modules are excluded. The application does not select `@py` in inspected calls. |
| `PyQt5` | Imported by many static source imports. PyInstaller analysis/hooks are expected to collect Qt modules/plugins; no explicit collect-all present. Build artifact needs GUI/platform-plugin smoke test. |
| `openpyxl` | Imported statically in `core/excel_logger.py`; expected to be discovered by Analysis. XLSX template files separately included. |
| ReportLab / Pillow | ReportLab imports are static. No explicit collect-all; validate fonts, optional native acceleration, and PDF export from frozen build. |
| pyqtgraph / NumPy | `dialogs/graphs_dialog.py` has local imports and is included in hidden imports. Static analysis normally sees imports within functions, but graph feature must be exercised in packaged build. |
| Selenium / psutil | Hidden imports explicitly list Selenium Edge modules and psutil/Windows extension modules. Selenium Manager/browser/Edge driver behavior may require network/browser binaries absent from app bundle. |
| pywin32 | Local source imports in fallback PDF paths are statically discoverable, but spec has no explicit win32com collection. Exercise Excel COM and LibreOffice fallback paths separately in packaged Windows build. |
| Serial/Windows USB | `serial`, `serial.tools.list_ports`, `serial.serialwin32`, and Windows list-port modules are named. Correct PySerial distribution must be ensured because the environment has a competing `serial` distribution. |

No `.spec` change was made. Potential validation action: build from a clean venv containing only declared runtime/build requirements, then smoke-test DMM/PSU/scope enumeration, APx CLR attachment, USB serial enumeration, PDF/XLSX reporting, graph dialogs and Ethernet self-test. Compare generated artifact imports against a build-time manifest. The repository's existing `dist/` content does not establish the exact production bundle contents.

## 9. Licensing and security assessment

### Licensing

- **PyQt5 is GPLv3 in the installed distribution metadata.** PyQt5 is also offered under a commercial license; Qt libraries in the wheel have their own LGPL terms. If ISTJ is proprietary/distributed, the organization must establish the applicable PyQt/Qt licensing path and redistribution notices/obligations. This audit does not provide legal advice or declare compatibility. Official PyQt distribution description explicitly notes GPLv3 and commercial licensing.
- PyInstaller reports GPLv2-or-later with a special exception in its package metadata. Review the exact license file/exception applicable to the distributed build toolchain and packaged components.
- Other package license identifiers are recorded from installed metadata where available. ReportLab states BSD license but does not provide an unambiguous SPDX identifier in metadata here; it is marked partial. Qt/PyQt and vendor runtime redistribution require separate review.
- No dependency is represented as defence-certified, security-certified or RCMA-approved.

### Security lookup performed 18 Nov 2026

Public GitHub security-advisory pages and OSV PyPI listing were consulted for selected packages. This was not a complete automated OSV batch query across every direct and transitive package; full vulnerability assessment is **NOT PERFORMED**. No “secure” conclusion is made.

| Package/version | Advisory finding checked | Applicability assessment |
|---|---|---|
| PyInstaller 6.17.0 | GHSA-9w2p-rh8c-v9g5 / CVE-2023-49797 affects versions `<5.13.1`; patched in 5.13.1. | Installed 6.17.0 is outside affected range. |
| PyInstaller 6.17.0 | GHSA-p2xp-xx3r-mffc / CVE-2025-59042 affects `<6.0.0`; patched 6.0.0. | Installed 6.17.0 is outside affected range. |
| PyInstaller 6.17.0 | GHSA-9fxf-4qw3-ghmr, published Aug 2026, lists affected `<6.22.1`; advisory details scope the 6.10+ issue to onefile builds. The checked ISTJ spec uses `COLLECT` onedir layout. | Version is numerically in advisory range, but the documented 6.10+ attack path is onefile-specific; current onedir spec appears outside that condition. Re-check advisory/build mode before any privileged/UAC deployment; build version still merits review. |
| Other direct/transitive Python packages | OSV PyPI listing and project advisory pages consulted selectively; no complete package/version matrix scan completed. | NOT PERFORMED for comprehensive applicability. Use an approved, pinned SBOM/advisory scanner in release CI. |

The installer README says the installer requires administrator privileges, while the installed application may also be launched elevated for filesystem access. Security review must consider runtime privilege, writeable directories, environment variables and installer behavior in the actual release configuration.

## 10. Source and official references

### Project evidence

- `mygui/requirements.txt` (previously blank; now pins source-environment direct runtime packages).
- `mygui/requirements-build.txt` (new build-tool pins).
- `mygui/pyvenv.cfg` and `mygui/Scripts/python.exe -m pip freeze` (Python 3.13.0 environment provenance).
- `mygui/ISTJ.spec` (hidden imports, hooks, data/binary collection, onedir build).
- `mygui/launcher.py`, `main3.py`, `core/`, `devices/`, `screens/`, `workers/`, `dialogs/`, `tests/`, `psu/`, `db/`.
- `../installer/README.txt` (NI-VISA, APx500, CP210x, LibreOffice, TekVISA and VC++ runtime notes).
- `../prereqs/Tektronix/`, `../prereqs/apx/`, `../prereqs/cp210x/`.
- `mygui/tests/unit_test/README.md` (unit tests use mocks; no physical instrument/port access).

### Package and vendor sources

- [PyQt5 PyPI license description](https://pypi.org/project/PyQt5/5.15.0/) (GPLv3 and commercial licensing statement).
- [PyQt5-Qt5 PyPI](https://pypi.org/project/PyQt5-Qt5/) (LGPL v3 notice).
- [PyVISA source repository](https://github.com/pyvisa/pyvisa) and [license](https://github.com/pyvisa/pyvisa/blob/main/LICENSE).
- [PyVISA-py documentation](https://github.com/pyvisa/pyvisa-py/blob/main/docs/source/installation.rst).
- [PySerial source](https://github.com/pyserial/pyserial).
- [pythonnet source](https://github.com/pythonnet/pythonnet).
- [openpyxl source](https://foss.heptapod.net/openpyxl/openpyxl).
- [ReportLab](https://www.reportlab.com/dev/docs/).
- [pyqtgraph source](https://github.com/pyqtgraph/pyqtgraph).
- [Selenium source](https://github.com/SeleniumHQ/selenium).
- [psutil source](https://github.com/giampaolo/psutil).
- [PyInstaller security advisories](https://github.com/pyinstaller/pyinstaller/security/advisories).
- [OSV vulnerability database](https://osv.dev/list?ecosystem=PyPI).
- Vendor runtime and driver links are installer/prerequisite references in the repository; installed versions were not inventoried on a target station.

## 11. Key findings and corrective actions

1. **Dependency declaration gap:** `requirements.txt` was blank despite direct imports. The file now lists direct runtime package pins observed in this venv; `requirements-build.txt` separates the freezer toolchain.
2. **Environment namespace collision:** both `pyserial==3.5` and an unrelated `serial==0.0.97` are installed and both claim top-level `serial`. The interpreter resolves `serial` from the shared `site-packages/serial` path, with distribution ownership reported as both. Remove the unrelated `serial` distribution from the controlled build venv and rebuild after change authorization; do not install it in new environments.
3. **Unneeded/conflicting VISA package:** unrelated `visa==1.0.0` is installed, while source imports `pyvisa`. It is not in requirements; remove from clean build venv after confirming no external scripts depend on it.
4. **Unneeded environment packages:** pandas, matplotlib, mysql-connector-python, PyYAML, requests and WeasyPrint are installed but no application import was found in the reviewed production paths. They are not included in runtime requirements. `numpy` is retained transitively for pyqtgraph; some installed packages may have pulled additional packages into the venv.
5. **Backend ambiguity:** spec bundles PyVISA-py; source uses default `ResourceManager()` and installer README calls for NI-VISA. Record the selected VISA backend on each release station; keep PyVISA-py optional until `@py` is intentionally configured.
6. **Packaging evidence gap:** static import analysis suggests most UI, workbook and PDF modules are discoverable, but deployed artifact contents are not evidenced. Add a clean-venv build and hardware-free frozen smoke test before promoting a release.
7. **Licensing:** PyQt5 GPLv3/commercial licensing requires explicit distribution review for this application; package inclusion alone does not establish legal compliance.
8. **Security:** advisory lookup was selective. A full vulnerability/SBOM assessment remains outstanding; pin versions and scan the complete locked artifact closure in release CI.

## 12. Verification status

Completed read-only checks: source import roots across 200 Python files parsed; venv `pip freeze` and installed metadata queried; PyInstaller spec and installer prerequisite README inspected; official package/license and selected advisory pages checked. No application tests, package installs, builds, instrument access, or hardware operations were performed. The new requirements files reflect installed environment evidence, not a validated clean install or a deployed-build lock.
