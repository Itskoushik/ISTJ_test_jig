# ISTJ Industrial Test Automation Application — Read-Only Technical Audit

**Audit date:** 2026-11-10  
**Scope:** Static source, configuration, test, packaging and working-tree inspection.  
**Audit mode:** Read-only. No application imports, tests, builds, database access, equipment commands or physical hardware operations were performed.  
**Repository:** `D:/workkkkkk/harvel systems/codes/gui`, branch `main`, HEAD `6546d0b`.

## Executive summary

The project has substantial protective structure: instrument registry snapshots are lock-protected and generation-aware; PSU transactions use shared locks; per-device monitor recovery is asynchronous; USB identity filtering ignores unknown IDs; reconnect events wait for listener handoff; and Single/Full Test cleanup generally runs outside the GUI thread. These are meaningful controls, but static inspection found important integration and assurance gaps.

| Severity | Count | Summary |
|---|---:|---|
| Critical | 0 | No source evidence established a critical issue in the inspected paths. |
| High | 2 | APx session is not published to the monitor’s authoritative registry on initial connection; abort/completion cleanup treats an APx OFF command as success without reading output state. |
| Medium | 4 | Monitor shutdown does not join reconnect/removal workers; normal completion requests CH1/CH2 OFF without readback; self-test report routing uses process-global active paths; windowed crash diagnostics do not cover all Qt/native termination classes. |
| Low | 2 | Calibration SQLite connection has no explicit close lifecycle; application logger silently drops file-write failures. |
| Informational | 2 | APx Connected represents API/session evidence, not independently verified physical hardware; generic USB interface GUID is not USBTMC-specific. |

Counts reflect distinct findings in the register below, not source-file count. Several risks require Windows/device runtime validation before final impact can be measured.

### Top actions

1. Publish the initial APx COM object into the **same `InstrumentRegistry` instance** owned by `HALApplication`/`DeviceMonitor`, and verify reconnect/navigation reads that same session.
2. Define whether APx generator cleanup requires physical OFF confirmation. If required by the safety case, query an authoritative generator/output state and treat inability to verify as cleanup failure.
3. Track and quiesce reconnect/removal jobs during monitor shutdown without blocking the GUI; prevent old jobs from mutating sessions after shutdown.
4. Use per-run report context objects instead of module-global active report paths, or serialize complete report lifecycles from create through finalize.
5. Decide and document whether normal completion requires PSU output readback; currently the completion path explicitly chooses command-only for CH1/CH2.

## Architecture and data flow reviewed

- `launcher.py` installs startup logging before importing `main3`; `HALApplication` constructs an `InstrumentRegistry`, registers it with `STM32RelayController`, owns the active `DeviceMonitor`, and coordinates navigation/shutdown.
- `workers/connection_worker.py` discovers PSU, scope, APx and MCU; `DeviceMonitor` publishes PSU/DMM/scope sessions and owns listener/reconnect state. APx has a separate `APX_SESSION_OWNER` and its own I/O/recovery locks.
- `devices/instrument_registry.py` stores immutable session records under an `RLock`, with generation compare-and-swap publication/disconnect operations. Handles are opened/closed by device-specific owners, not by the registry.
- Single and Full Test screens coordinate test workers, abort workers, PSU/APx/relay cleanup and partial-report decisions. The GUI communicates with background work through Qt signals and event/coordinator objects.
- `core.paths` selects install/bundle paths and writable data paths; `db.db_paths` puts runtime DBs in AppData for frozen builds and keeps the trusted manifest beside the executable. The Inno Setup script independently contains a release hash constant and install/uninstall rules.
- `tests/unit_test/README.md` says the unit tests use mocks and do not open physical instruments or ports. The audit did not execute them.

## Findings register

### F-01 — Initial APx session is not published to the application registry

- **Severity/category:** High — session ownership, monitoring/recovery integration.
- **Evidence:** CONFIRMED from source wiring; physical runtime symptom NOT VERIFIED.
- **Locations:** `devices/apx_analyzer.py:137-175` (`APxSessionOwner.publish`); `devices/instrument_registry.py:27-34` (registry class, no module singleton); `devices/device_monitor.py:622-638` (`publish_worker_sessions`); `workers/connection_worker.py:150-164`; `main3.py:809-815`, `1414-1428`.
- **Behavior:** `APxSessionOwner.publish()` imports `instrument_registry` as a module-level singleton, but the inspected module defines only `InstrumentRegistry` and no such object. The import/attribute failure is swallowed. The monitor’s initial `publish_worker_sessions()` publishes PSU, DMM and scope only. `ConnectionWorker` sets APx status/handle but does not publish to the monitor registry. The application later derives visible connection status from the registry snapshot.
- **Scenario and impact:** APx connects during initial discovery and appears connected. On a later Equipment Self Check/navigation refresh, `resume_equipment_monitoring()` reads the registry’s empty `audio_analyzer` record and sets the APx status false, leading to a false disconnect or unnecessary recovery. It also means registry generation/session ownership is not authoritative for the initial APx session.
- **Recommendation:** Inject the application registry into APx session publication or publish the validated APx session from the connection/monitor owner. Ensure one registry instance is used and update it before UI status refresh.
- **Regression test:** Mock initial APx connection, assert the exact application registry receives the same handle and that a monitor resume preserves connected state; verify one reconnect event only after listener handoff.

### F-02 — APx cleanup treats an OFF command result as physical OFF

- **Severity/category:** High — hardware safety / abort and completion cleanup.
- **Evidence:** CONFIRMED by explicit function behavior; physical APx output state NOT VERIFIED.
- **Locations:** `screens/full_test_screen.py:315-331`; `screens/single_test_interface.py:427-443`; callers in Full Test `:257` and Single Test `:353` (normal completion), with abort callers near `:5016-5048` in both screens.
- **Behavior:** Cleanup calls `generator_control(..., state="off")`, accepts only a returned `True`, and records success. The helper’s docstring explicitly says there is no readback query; log text says output state was not queried. Completion cleanup uses this Boolean as a precondition for relay reset.
- **Scenario and impact:** API command invocation returns success while the APx application, remote session, generator path or physical output state does not transition to OFF. Cleanup can report APx safe and proceed to relay reset even though physical OFF was not independently confirmed.
- **Recommendation:** Agree the required APx safety contract with the instrument owner. If physical OFF confirmation is required, use a vendor-supported state readback on the still-authoritative session and fail closed on unavailable/ambiguous readback. Do not infer hardware state from a successful method call.
- **Regression test:** Fake API returns success for OFF while state remains ON or unreadable; assert cleanup reports unverified/failure and does not claim the precondition succeeded. Separately verify confirmed OFF proceeds.

### F-03 — DeviceMonitor shutdown requests reconnect cancellation but does not join reconnect/removal jobs

- **Severity/category:** Medium — thread lifecycle, session ownership race.
- **Evidence:** POTENTIAL; actual race timing and device-driver cancellation behavior NOT VERIFIED.
- **Locations:** `devices/device_monitor.py:93-121` (`_DeviceReconnectThread.run`); `:124-158` (`_DeviceRemovalThread.run`); `:1085-1124` (`stop_all`).
- **Behavior:** `stop_all()` sets shutdown, increments reconnect generations, requests interruption on reconnect and APx threads, and waits up to two seconds for listener threads. It neither waits for `_reconnect_jobs` nor `_removal_jobs`. `_DeviceReconnectThread.run()` invokes the selected strategy without checking interruption before/after it and emits a result when done. Result callbacks are gated by shutdown/generation, but the recovery strategy itself can be doing VISA/COM work and may publish/replace a session before callback suppression applies.
- **Scenario and impact:** Navigation/application shutdown overlaps a slow reconnect/removal operation. GUI callbacks are ignored, but the worker can outlive monitoring and may still open, close or publish device resources while another owner shuts down or reinitializes them. A monitor/screen destruction while a QThread is active also raises ownership risk, though references may remain held in dictionaries.
- **Recommendation:** Add a non-GUI asynchronous shutdown coordinator that tracks reconnect and removal jobs, cancels cooperatively, awaits their completion, and disallows publication after the shutdown generation. Retain QThread references until `finished`.
- **Regression test:** Block a mocked reconnect and removal strategy at a synchronization event, invoke shutdown, and verify UI remains responsive, shutdown is pending, no publication occurs after cancellation, and all worker references are released only after `finished`.

### F-04 — Normal test completion deliberately omits CH1/CH2 state readback

- **Severity/category:** Medium — PSU safety verification / cleanup policy.
- **Evidence:** CONFIRMED behavior; physical PSU output outcome NOT VERIFIED.
- **Locations:** `psu/psu_transactions.py:115-136`; Single Test `screens/single_test_interface.py:350-355`; Full Test `screens/full_test_screen.py:254-260`.
- **Behavior:** Normal completion calls `_abort_shutdown_psu_ch1_ch2(..., command_off=True, verify_output=False)`. `run_psu_transaction` then marks each channel operation successful when the OFF write returns without exception; it records that verification was not required and performs no `:OUTP? CHx` query. That success permits APx cleanup and relay reset.
- **Scenario and impact:** The transport accepts a write but the supply output remains on or fails to transition. The completion sequence treats it as successful and may proceed to relay reset without readback evidence.
- **Recommendation:** Confirm whether the normal-completion safety policy requires verified OFF. If so, use `verify_output=True` and ensure cleanup gates relay reset on readback. Preserve CH3 policy and separately test it.
- **Regression test:** Mock an OFF write that returns but readback is ON; verify cleanup does not claim safe shutdown or proceed through any dependent reset path.

### F-05 — Self-test Excel report path is process-global, permitting cross-run routing

- **Severity/category:** Medium — report integrity / shared mutable state.
- **Evidence:** CONFIRMED global mutable routing; overlap in production is POTENTIAL.
- **Locations:** `core/excel_logger.py:31-35`, `:413-428`, `:449-463`, `:496-537`.
- **Behavior:** `CURRENT_SELF_TEST_REPORT_PATH` is one module-level variable. Creating a report replaces it; later cell writes and finalization read the current global path rather than receiving a run-specific report object. The Excel lock protects each file operation, but does not lock the whole create→write→finalize lifecycle.
- **Scenario and impact:** Two self-test producers overlap: run A creates report A, run B creates report B, then A writes/finalizes while the global points to B. Results/logs can be written into or finalize the wrong report. Timestamp collisions are separately handled on final rename but do not protect routing.
- **Recommendation:** Make report path an explicit per-run context/token passed to writes/finalization, or hold a lifecycle lock across report ownership; avoid a single active-path global.
- **Regression test:** Interleave two mocked runs at create/write/finalize barriers and assert every cell, log and final file stays with its originating run.

### F-06 — APx “Connected” means API session responsive/non-demo, not physical analyzer verification

- **Severity/category:** Informational — status semantics / operator visibility.
- **Evidence:** CONFIRMED limits of inspected probe; physical hardware status NOT VERIFIED.
- **Locations:** `devices/apx_analyzer.py:492-512`, `:582-658`; `workers/connection_worker.py:150-164`.
- **Behavior:** Health checks read software version and `IsDemoMode`; `connect_apx()` publishes a healthy non-demo API proxy. Initial connection marks Audio Analyzer connected based on `connect_apx()` success. The inspected path does not establish physical APx525B presence through a vendor-supported hardware identity/availability query.
- **Scenario and impact:** A live API process/proxy is responsive and non-demo while the physical analyzer or required hardware route is absent/unavailable; the UI can report Connected and enable a test that later fails at use time.
- **Recommendation:** Define the UI label as API/session connectivity unless the vendor API exposes validated hardware identity. If no supported physical evidence exists, show that limitation in diagnostics/status documentation; do not invent a hardware check.
- **Regression test:** Mock responsive non-demo API with unavailable hardware evidence and assert UI semantics match the agreed API-only state. Physical validation requires a real APx525B and is outside this audit.

### F-07 — Calibration database connection has no explicit screen lifecycle close

- **Severity/category:** Low — resource lifecycle.
- **Evidence:** LIKELY resource retention from source; long-session effect NOT VERIFIED.
- **Locations:** `screens/equipment_self_check_screen.py:103-106` (`CalibrationDB.__init__`); use at screen initialization near `:200`; screen close handler near `:1837`.
- **Behavior:** `CalibrationDB` opens a SQLite connection and provides reads/writes but no close/context-manager method. The screen’s close path does not explicitly close this connection.
- **Scenario and impact:** Repeated construction/destruction of Equipment Self Check screens can retain SQLite handles until object/connection garbage collection; Windows may keep database files locked longer and shutdown behavior is less deterministic.
- **Recommendation:** Give the DB wrapper an idempotent close and invoke it at final screen disposal; preserve cached screens by closing only when they are actually destroyed.
- **Regression test:** Construct/close/dispose the screen and assert the connection is closed and the DB can be renamed/reopened immediately on Windows.

### F-08 — Logger silently discards file-write failures

- **Severity/category:** Low — crash/logging stability.
- **Evidence:** CONFIRMED.
- **Locations:** `core/logger.py:16-26`.
- **Behavior:** `Logger.log()` appends to in-memory logs, but catches all exceptions from opening/writing the configured log file and discards them.
- **Scenario and impact:** Disk full, permission denial, path removal or sharing violation causes persistent diagnostics to stop while callers receive no signal; later audit trail may be incomplete.
- **Recommendation:** Preserve application operation but report a bounded diagnostic to the startup logger/stderr fallback and expose persistent logging health without recursively calling the same failing logger.
- **Regression test:** Patch file open to raise and assert the logging failure is surfaced through the independent fallback while no recursive exception occurs.

### F-09 — Windowed diagnostics cannot capture every Qt callback or native failure class

- **Severity/category:** Medium — crash observability.
- **Evidence:** CONFIRMED hook coverage; unhandled event class details NOT VERIFIED.
- **Locations:** `launcher.py:4-9`; `core/bootstrap_logging.py:154-205`; `core/exception_handler.py:10-20`.
- **Behavior:** Startup logging installs `sys.excepthook`, `threading.excepthook` and `faulthandler` when a file is available. The inspected bootstrap does not install `sys.unraisablehook`; Qt slot exceptions may be routed by PyQt’s event loop rather than the ordinary main-thread hook, and native/vendor process termination can bypass Python hooks. `core.exception_handler.global_exception_handler` exists but source search found no install/use reference; it is not the startup mechanism.
- **Scenario and impact:** A callback exception, unraisable finalizer error, CLR/native crash or hard process termination may not leave a complete Python traceback in `istj_startup.log`. Faulthandler can help for supported fatal signals but is not a complete crash reporter.
- **Recommendation:** Document diagnostic coverage and add explicit guarded wrappers for critical Qt slots/vendor boundaries; consider Windows crash dump support if operational requirements need native crash evidence. Avoid claiming every sudden exit is captured.
- **Regression test:** In a subprocess, separately exercise an uncaught main exception, thread exception, Qt slot exception and native/fatal termination simulation; assert only the supported classes are reported and document platform limitations.

### F-10 — Generic USB interface notification is not USBTMC-specific

- **Severity/category:** Informational — monitoring scope.
- **Evidence:** CONFIRMED from GUID constant and path filter.
- **Locations:** `devices/windows_device_notifications.py:18-29`, `:32-48`, `:82-90`.
- **Behavior:** The registered GUID is Microsoft `GUID_DEVINTERFACE_USB_DEVICE` (`A5DCBF10-6530-11D2-901F-00C04FB951ED`), a generic USB device-interface notification. It classifies known VID/PID values for Rigol PSU/DMM and Tek scope, recognizes STM32 VID, and returns UNKNOWN for unrecognized paths. It is not a USBTMC-specific notification class.
- **Scenario and impact:** USB device events are observed at a broad interface level, then only known identifiers trigger instrument-specific paths. A different instrument ID or driver interface may not be mapped; APx COM connectivity is handled separately. This is not proof of all USBTMC endpoint changes being identified.
- **Recommendation:** Keep the distinction explicit in requirements and logs. Test known IDs, unknown IDs, hubs, 32/64-bit notification structures and repeated register/unregister on supported Windows versions.
- **Regression test:** Mock Windows notification payloads for known/unknown IDs; Windows hardware/PnP behavior remains a separate verification requirement.

## Threading, races and deadlock assessment

- **Confirmed protection:** Registry publication and snapshots use an `RLock`; PSU transactions acquire shared session and I/O locks; DMM listener operations use the shared DMM lock; oscilloscope path has `OSC_IO_LOCK`; APx proxy operations are guarded by `APX_IO_LOCK` and recovery by `APX_RECOVERY_LOCK`. Monitor reconnect is one tracked thread per UI device name; stale result generations and shutdown are checked in the GUI callback.
- **Confirmed race window:** F-03: interruption is requested but reconnect/removal jobs are not joined by `DeviceMonitor.stop_all()`. This is a lifecycle race window; whether it produces a conflicting hardware operation depends on strategy cancellation and timing and remains POTENTIAL.
- **Potential APx thread affinity:** APx calls are serialized by a Python lock but may originate from connection, test, monitor and recovery threads. No explicit COM apartment/thread marshalling is visible in the audited wrapper. If the vendor’s COM object has apartment affinity, a lock alone does not marshal calls. Vendor contract and Windows behavior were not verified; classify as a validation question, not a confirmed defect.
- **Global report routing:** F-05 creates a potential race across overlapping self-tests; per-operation Excel locking does not provide lifecycle ownership.
- **No confirmed lock-order deadlock** was established from source reviewed. The audit did not execute lock instrumentation or physical driver calls. Monitor stop waits are bounded for listeners (two seconds), so they do not block indefinitely at that site, but the call’s GUI-thread location and UX impact depend on caller.

## Hardware session ownership and safety

### PSU

- `InstrumentRegistry` is a metadata/session reference store and does not open or close handles. PSU transactions use owner locking and keep a transaction on a resolved handle.
- Emergency shutdown paths have channel readback logic and can target all three channels; the Single Test helper explicitly queries `OUTP?` for each of CH1–CH3 (`screens/single_test_interface.py:2457-2472`). That emergency-all policy can turn CH3 off, so callers must remain limited to intentional emergency paths.
- Normal completion explicitly invokes CH1/CH2 shutdown with `verify_output=False` (F-04); this is command evidence, not output-state evidence. Full physical state is NOT VERIFIED.
- No evidence in this static review establishes that a failed PSU readback is treated as OFF in the audited abort transaction; on verified paths it accepts only normalized `0`/`OFF`.

### DMM and oscilloscope

- Registry records carry the handle, ResourceManager owner and I/O lock. Monitor-specific recovery creates/publishes sessions, and listeners are rebound from registry state. DMM also has a module-level reader reference (`core.dmm_reader`), which makes handoff correctness dependent on update ordering; focused lifecycle tests exist but were not run.
- Scope listener operations use a connection object and shared lock. Borrower release/recovery behavior is spread across device helper and screens; static inspection cannot verify physical VISA behavior or whether every exceptional path returns a live session.
- No direct evidence of a duplicate global session owner was established for DMM/scope in this audit; runtime lifecycle and VISA resource-manager release remain NOT VERIFIED.

### APx525B

- APx has a dedicated `APX_SESSION_OWNER`, generation, I/O `RLock` and recovery `Lock`; unhealthy API probe retires the Python proxy without closing the vendor application. Initial application-registry publication is broken as described in F-01.
- The health probe reads software version and demo flag, so its label proves API responsiveness and non-demo state only, not physical instrument presence (F-06).
- Cleanup sends OFF without querying final state (F-02). Vendor COM apartment/thread affinity and process ownership were not verified against Audio Precision documentation or on Windows hardware.

### ISTJ/STM32 and relays

- `STM32RelayController` owns cached serial/default-state connection fields and can register a session registry. The recovery path discovers COM ports and validates serial transmission with bounded attempts; the source includes explicit success handling for valid empty response as `ALREADY_SYNCED` in its readiness method. Other `sync()` code has distinct Boolean semantics; callers must not conflate low-level `sync()` Boolean with higher-level readiness status.
- Relay reset helpers in both test screens call `set_default_states` through bounded retry and require a true result before reporting ACK success (`screens/full_test_screen.py:286-312`; corresponding Single Test helper near `:398-424`). The final result is not physical relay-contact feedback; it is protocol acknowledgement.
- Abort cleanup temporarily clears an already-set abort event around the final relay sweep and restores it in `finally` (`_reset_relays_with_diagnostics` in both screens). This is deliberate to allow final safe reset after workers stop; it warrants a regression invariant that no test operation resumes in that interval. No physical relay state was tested.
- Windows PnP mapping ignores unknown USB paths. It uses the generic USB device-interface GUID, not a USBTMC-specific GUID (F-10).

## Test lifecycle and abort/navigation

- Both screens have separate QThread-based test workers, abort wait/coordinator logic, report decision dialogs, cleanup workers and exit finalizers. The report decision dialog overrides reject/close to keep Save/Discard pending (Full Test `:4682-4689`, Single Test near `:4675-4682`); this is a protective property confirmed by source, not runtime.
- Abort state and cleanup flags are numerous. Current logic checks worker/coordinator states and gates repeated cleanup, but this audit did not execute races between abort, normal completion, window close and application exit.
- Back/close acceptance during cleanup is asynchronous and must be validated with Qt event-loop integration tests; stale coordinator/worker lifecycle remains NOT VERIFIED.
- Source contains many blocking sleeps and waits in both large screen modules. Sleeps inside worker threads are generally expected; static search cannot prove each call context. Test review should distinguish GUI handlers from worker paths, especially any `wait()` executed in `closeEvent` or screen navigation.
- No finding claims a reproduced abort deadlock. Preserve Save/Discard as explicit operator action; no change was made.

## Database, reports, runtime paths and uninstall

- Frozen builds set `APP_DATA_DIR` to `%LOCALAPPDATA%\Harvel Systems\ISTJ`; development builds use checkout `app_data` (`core/paths.py:6-20`). The module creates log/report directories at import (`:95-102`) and copies legacy install-folder logs/reports/app_data only when a destination does not already exist (`:26-65`).
- Writable DBs are under `APP_DATA_DIR\db\database`; trusted hash path is install-local, beside the executable (`db/db_paths.py:21-23`). Legacy database migration skips `istj.hash` and existing destination files (`:26-62`). This gives one runtime hash source in frozen mode where the installed manifest exists; actual signed-release correctness cannot be inferred from source alone.
- Inno Setup uninstall rules remove install resources and hash metadata only, not AppData logs/reports (`installer/inno_setup.iss:132-144`). This is consistent with preserving persistent history, though a real uninstall/reinstall was not performed.
- Exact configured output roots: `APP_DATA_DIR/logs/connection logs`, `logs/test_logs`, `logs/calibration_logs`, `logs/logs_detailed`, `logs/logs_pdf`, `logs/logs_self_test`, `logs/equipment_check_logs`; reports under `test_reports/calibration_reports`, `test_reports/pdfs`, `test_reports/self-test-reports`, `test_reports/xl`; and `db/test report excel` (`core/paths.py:67-82`, `db/db_paths.py:65-79`).
- `CalibrationDB` keeps a `sqlite3.Connection` without an explicit close method (F-07). Most login DB usage inspected uses `try/finally` or closes immediately; no SQLite stress/locking test was run.
- Self-test report routing is globally mutable (F-05). Report finalize uses minute-granularity naming with suffix collision handling (`core/excel_logger.py:513-536`), but a path owner race can still route to the wrong run before collision handling is reached.

## Packaging and integrity

- `ISTJ.spec` is configured windowed unless `ISTJ_BUILD_CONSOLE=1` and bundles Excel templates, `resourses`, Python.NET/clr_loader collections, and PyVISA submodules. It analyzes `launcher.py` (`ISTJ.spec:6-19`, `:22-34`, `:37-63`).
- The current source tree’s `dist/ISTJ` contents were already marked deleted/modified in the initial Git status; the packaged folder was unavailable for a clean artifact inventory. Do not infer the current build contains or excludes every runtime dependency from the spec alone.
- Installer embeds hash prefix `2b410bb9a7e7527f` (`installer/inno_setup.iss:159-160`) and checks the installed executable before writing `{app}\db\database\istj.hash` (`:389-402`). This audit did not alter or independently validate the release hash. The user-provided historical signed-hash prefix is not treated as authoritative for this source snapshot.
- The installer’s AppData uninstall delete rules target only old hash metadata (`:142-144`), not historical records. Real signing, installation and Windows readiness verification are NOT VERIFIED.

## Logging and crash stability

- `launcher.py` installs the startup logger before importing GUI modules; bootstrap installs stdout/stderr proxies, Python and thread exception hooks, and faulthandler when available. This improves startup diagnostics in windowed builds.
- `Logger.log()` suppresses all file errors (F-08), while bootstrap also has guarded logger-failure paths. Qt callback exceptions, unraisable exceptions, CLR/native crashes and process termination are not all guaranteed to produce a Python traceback (F-09).
- Startup logger is configured to an append-only file under application data/fallback temp; filesystem permissions, disk-full behavior, crash-file retention and multi-process log contention were not runtime-tested.

## Test suite quality and coverage observations

- Inventory found 100 files under `tests/` and 62 `test*.py` modules under `tests/unit_test`; the unit-test README says these tests mock hardware and do not open physical instruments/ports.
- Existing tests cover monitoring latency, DMM session lifecycle, PSU transaction ownership, relay-state tracking, abort sequencing, windowed logging, and close lifecycle. Their existence is evidence of intended contracts, not evidence they pass now; tests were not run per the read-only instruction.
- Test source includes event-driven barriers and bounded waits, as well as short polling sleeps. Static inspection found at least some tests asserting source text (for example `test_log_rendering.py` checks a source string), which is weaker than exercising behavior. Do not infer the whole suite is source-only.
- Coverage gaps: APx initial connection→same registry→screen navigation; generator OFF readback failure; monitor shutdown while reconnect/removal workers are blocked; two report lifecycles interleaving; calibrated DB close lifecycle; Qt callback exceptions and crash diagnostics; Windows PnP on real device interfaces; and hardware-state verification for PSU/relays.
- No test execution, physical instrument access, USB/COM changes, database open or installer run was performed.

## Recommended remediation roadmap

| Priority | Work | Why / acceptance evidence |
|---|---|---|
| P0 | Fix APx initial registry publication using injected authoritative registry (F-01). | Integration tests show same APx handle/generation survives monitor resume/navigation and no false disconnect. |
| P0 | Decide and enforce APx OFF verification contract (F-02). | Mocked ON, OFF, timeout and unavailable readback scenarios fail closed as required; then validate on physical APx525B. |
| P1 | Add monitor shutdown coordinator for reconnect/removal jobs (F-03). | Blocked-worker tests demonstrate responsive GUI, no post-shutdown publication and retained QThread ownership until finish. |
| P1 | Decide normal-completion PSU readback policy and align cleanup gates (F-04). | ON/missing/error readbacks prevent success; preserve CH3 rule and test separately. |
| P1 | Replace report globals with per-run report context (F-05). | Deterministic interleaving test proves no cross-run report writes/finalization. |
| P2 | Improve logger fallback and explicit calibration DB close (F-07/F-08). | Fault-injected write failures visible; DB can be promptly reopened after lifecycle end. |
| P2 | Document API-only APx status and crash observability; add supported Qt/vendor diagnostics (F-06/F-09). | UI semantics and crash coverage claims are tested/documented without asserting unavailable physical evidence. |
| P3 | Validate generic USB notifications and package/install lifecycle on supported Windows hardware (F-10 and packaging). | Real Windows PnP, signed artifact, install/update/uninstall and readiness evidence archived separately from mocks. |

## Evidence and limitations

- **Read-only evidence:** line-level source/configuration inspection, Git status and test inventory. Recommendations are not implemented.
- **No tests run:** running a broad suite could exercise hardware or alter report/database outputs; it was excluded by the audit instruction. Unit-test documentation identifies hardware tests as mocked, but no runtime verification was performed here.
- **No hardware verification:** PSU/DMM/scope/APx/STM32, relay state, VISA resource managers, Windows USB notifications, COM reconnect and vendor API behavior were not exercised.
- **Build/install not verified:** the current working tree already contains broad changes and deleted/modified distribution files. No PyInstaller or Inno Setup build was run.
- **Working-tree preservation:** the pre-audit snapshot had 723 status entries. After report creation, the final status was compared with the snapshot; only the two requested report paths should be new. Pre-existing modified/deleted/untracked work is left intact. This report is not a certification or functional safety assessment.

