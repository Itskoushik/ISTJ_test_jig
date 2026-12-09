from PyQt5.QtCore import QThread, pyqtSignal
from threading import Event, RLock
import time
from devices.power_supply import discover_power_supply
from devices.microcontroller import discover_microcontroller
from devices.apx_analyzer import connect_apx, get_apx, reconnect_apx_session
from devices.visa_auto_detector import scan_all_instruments
from devices.oscilloscope import OscilloscopeConnection
from core.crash_diagnostics import event as crash_event

class ConnectionWorker(QThread):
    """
    Worker thread for device discovery.
    Integrates real oscilloscope VISA discovery into existing placeholder flow.
    """
    log_signal = pyqtSignal(str, bool)
    connection_complete = pyqtSignal(bool)
    psu_session_changed = pyqtSignal(object, str)
    

    def __init__(self, instrument_registry=None):
        super().__init__()
        self.instrument_registry = instrument_registry
        self.oscilloscope_connection = None
        self.oscilloscope_found = False
        self.microcontroller_found = False
        self.claimed_visa_resources = set()
        self.dmm_connection = None
        self.device_identities = {}
        self.device_status = {}
        self.scope_manager = OscilloscopeConnection()
        self.psu_inst = None  # ✅ Store live PSU instance
        # Shared by the connection-time CH3 setup, Device Monitor, and the
        # Test Selection disconnect transaction for this PSU handle.
        published_psu = (
            instrument_registry.get("psu") if instrument_registry is not None else None
        )
        self.psu_lock = getattr(published_psu, "io_lock", None) or RLock()
        self.psu_session_generation = 0
        self.psu_session_valid = False
        self.previous_psu_inst = None
        self._shutdown_event = Event()
        # Missing handle does not prove the PSU outputs are OFF. This marker
        # is set only after verified three-channel shutdown.
        self._psu_shutdown_verified_off = False
        self.psu_identity = None
        self.psu_connection = None
        self.resource_managers = {}

        self.device_status = {
            "PSU (Power Supply)": False,
            "Audio Analyzer": False,
            "Microcontroller": False,
            "DMM (Digital Multimeter)": False,
            "Oscilloscope": False,
        }
        if published_psu is not None and published_psu.connected and published_psu.handle is not None:
            self.psu_inst = published_psu.handle
            self.psu_session_valid = True
            self.psu_connection = published_psu.resource_name
            self.psu_identity = published_psu.identity
            if published_psu.resource_manager is not None:
                self.resource_managers["psu"] = published_psu.resource_manager
            self.device_status["PSU (Power Supply)"] = True

    def publish_psu_session(self, handle, source="PSU session update", *,
                            resource_name=None, identity=None,
                            resource_manager=None):
        """Update the PSU owner and publish its session to the app registry."""
        with self.psu_lock:
            previous_owner_handle = self.psu_inst
            registry = self.instrument_registry
            current = registry.get("psu") if registry is not None else None

            # A stale/empty ConnectionWorker cannot overwrite or invalidate a
            # newer session already published by the application registry.
            if (current is not None and current.connected and current.handle is not handle
                    and previous_owner_handle is not current.handle):
                handle = current.handle
                resource_name = current.resource_name
                identity = current.identity
                resource_manager = current.resource_manager
                source = f"{source} (adopted current registry session)"

            if handle is not self.psu_inst:
                self.psu_session_generation += 1
            self.psu_inst = handle
            self.psu_session_valid = handle is not None
            self.device_status["PSU (Power Supply)"] = handle is not None
            if resource_name:
                self.psu_connection = resource_name
            elif handle is not None:
                self.psu_connection = getattr(handle, "resource_name", self.psu_connection)
            if identity:
                self.psu_identity = identity
            if resource_manager is not None:
                self.resource_managers["psu"] = resource_manager
            if handle is not None:
                self._psu_shutdown_unverified = False
                self._psu_shutdown_verified_off = False

            if registry is not None:
                current = registry.get("psu")
                if handle is None:
                    if current.connected or current.handle is not None:
                        registry.mark_disconnected(
                            "psu", source, expected_generation=current.generation,
                            clear_handle=True, source="ConnectionWorker",
                        )
                else:
                    published = registry.publish(
                        "psu", handle,
                        resource_name=resource_name or getattr(handle, "resource_name", None),
                        identity=identity,
                        resource_manager=resource_manager,
                        resource_manager_owner="devices.power_supply",
                        io_lock=self.psu_lock,
                        expected_generation=current.generation,
                    )
                    if published is None:
                        winner = registry.get("psu")
                        if winner.connected and winner.handle is not handle:
                            self.psu_inst = winner.handle
                            self.psu_session_valid = True
                            self.psu_connection = winner.resource_name
                            self.psu_identity = winner.identity
                            self.resource_managers["psu"] = winner.resource_manager
                            handle = winner.handle
                        elif not winner.connected:
                            print(
                                "[CONNECTION REGISTRY] PSU publication lost a generation race; "
                                "registry remains disconnected", flush=True,
                            )
            self.psu_session_changed.emit(self.psu_inst, source)
            return self.psu_inst

    def request_shutdown(self):
        """Cancel startup stages before the application sends PSU OFF commands."""
        self._shutdown_event.set()
        try:
            self.requestInterruption()
        except RuntimeError:
            pass
        print("[CONNECTION] Startup cancellation requested for application shutdown", flush=True)

    def _shutdown_requested(self) -> bool:
        return self._shutdown_event.is_set() or self.isInterruptionRequested()

    def _reuse_published_psu(self):
        registry = self.instrument_registry
        if registry is None:
            return None
        session = registry.get("psu")
        handle = session.handle
        if not session.connected or handle is None:
            return None
        self.psu_lock = session.io_lock or self.psu_lock
        try:
            with self.psu_lock:
                identity = str(handle.query("*IDN?")).strip()
            if "RIGOL" not in identity.upper() or "DP832" not in identity.upper():
                raise RuntimeError(f"Published PSU identity is not DP832: {identity!r}")
        except Exception as exc:
            self.previous_psu_inst = handle
            self.psu_inst = handle
            self.psu_connection = session.resource_name
            self.psu_identity = session.identity
            if session.resource_manager is not None:
                self.resource_managers["psu"] = session.resource_manager
            print(
                f"[CONNECTION] Existing PSU session validation failed; retaining it for recovery: "
                f"{type(exc).__name__}: {exc}", flush=True,
            )
            return None

        self.previous_psu_inst = None
        self.publish_psu_session(
            handle, "connection retry reused published PSU session",
            resource_name=session.resource_name,
            identity=session.identity or identity,
            resource_manager=session.resource_manager,
        )
        print(
            f"[CONNECTION] Reusing published PSU session resource={session.resource_name!r} "
            f"handle_id={id(handle)} lock_id={id(self.psu_lock)}", flush=True,
        )
        return session.resource_name, handle

    @staticmethod
    def _validate_existing_scan_session(key, session, io_lock):
        """Validate an existing registry handle before reusing it after a scan."""
        handle = session.handle
        if handle is None:
            return False
        try:
            if key == "oscilloscope":
                from devices.oscilloscope_connection import OSC_IO_LOCK, OSC_SESSION_LOCK
                with OSC_SESSION_LOCK:
                    with OSC_IO_LOCK:
                        identity = str(handle.query("*IDN?")).strip()
            else:
                with io_lock:
                    identity = str(handle.query("*IDN?")).strip()
            if not identity or (session.identity and identity != session.identity):
                return False
            if key == "dmm":
                return "RIGOL" in identity.upper() and "DM" in identity.upper()
            from devices.visa_auto_detector import classify_device
            return classify_device(identity) == "oscilloscope"
        except Exception:
            return False

    def _publish_scanned_session(self, key, attribute, candidate, *, identity,
                                 resource_manager, resource_manager_owner, io_lock):
        """Publish scan results while preserving a valid newer registry handle."""
        registry = self.instrument_registry
        if registry is None:
            setattr(self, attribute, candidate)
            return candidate

        current = registry.get(key)
        if current.connected and current.handle is not candidate:
            if self._validate_existing_scan_session(key, current, io_lock):
                if candidate is not None:
                    try:
                        candidate.close()
                    except Exception:
                        pass
                setattr(self, attribute, current.handle)
                label = "DMM (Digital Multimeter)" if key == "dmm" else "Oscilloscope"
                self.device_status[label] = True
                self.device_identities[key] = current.identity
                if key == "dmm":
                    from core import dmm_reader
                    with dmm_reader._dmm_lock:
                        dmm_reader._dmm = current.handle
                        dmm_reader._rm = current.resource_manager
                return current.handle
            retired = registry.mark_disconnected(
                key, "Previously published session failed connection-time validation",
                expected_generation=current.generation, clear_handle=True,
                source="ConnectionWorker reconciliation",
            )
            if retired is None:
                current = registry.get(key)
                if (current.connected
                        and self._validate_existing_scan_session(key, current, io_lock)):
                    if candidate is not None:
                        try:
                            candidate.close()
                        except Exception:
                            pass
                    setattr(self, attribute, current.handle)
                    label = "DMM (Digital Multimeter)" if key == "dmm" else "Oscilloscope"
                    self.device_status[label] = True
                    self.device_identities[key] = current.identity
                    if key == "dmm":
                        from core import dmm_reader
                        with dmm_reader._dmm_lock:
                            dmm_reader._dmm = current.handle
                            dmm_reader._rm = current.resource_manager
                    return current.handle
                current = registry.get(key)

        label = "DMM (Digital Multimeter)" if key == "dmm" else "Oscilloscope"
        if candidate is None:
            setattr(self, attribute, None)
            self.device_status[label] = False
            return None

        published = registry.publish(
            key, candidate,
            resource_name=getattr(candidate, "resource_name", None),
            identity=identity,
            resource_manager=resource_manager,
            resource_manager_owner=resource_manager_owner,
            io_lock=io_lock,
            expected_generation=current.generation,
        )
        if published is None:
            winner = registry.get(key)
            if (winner.connected and winner.handle is not candidate
                    and self._validate_existing_scan_session(key, winner, io_lock)):
                try:
                    candidate.close()
                except Exception:
                    pass
                candidate = winner.handle
                identity = winner.identity
                resource_manager = winner.resource_manager
            else:
                try:
                    candidate.close()
                except Exception:
                    pass
                setattr(self, attribute, None)
                return None
        setattr(self, attribute, candidate)
        self.device_status[label] = True
        self.device_identities[key] = identity
        if key == "dmm":
            from core import dmm_reader
            with dmm_reader._dmm_lock:
                dmm_reader._dmm = candidate
                dmm_reader._rm = resource_manager
        return candidate

    def run(self):
        """Keep unexpected discovery errors from escaping the worker thread."""
        try:
            self._run_connection()
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            stage = getattr(self, "_connection_stage", "Connection setup")
            if stage == "Instrument scan (DMM and Oscilloscope)":
                self.device_status["DMM (Digital Multimeter)"] = False
                self.device_status["Oscilloscope"] = False
                self.log_signal.emit(f"DMM discovery exception: {detail}", True)
                self.log_signal.emit(f"Oscilloscope discovery exception: {detail}", True)
            else:
                stage_device = {
                    "Power Supply": "Power Supply",
                    "Audio Analyzer": "Audio Analyzer",
                    "Microcontroller": "Microcontroller",
                }.get(stage)
                if stage_device == "Power Supply":
                    self.device_status["PSU (Power Supply)"] = False
                elif stage_device == "Audio Analyzer":
                    self.device_status["Audio Analyzer"] = False
                elif stage_device == "Microcontroller":
                    self.device_status["Microcontroller"] = False
                label = stage_device or "Connection setup"
                self.log_signal.emit(f"{label} connection exception: {detail}", True)
            self.connection_complete.emit(False)

    def _run_connection(self):
        """
        Execute device discovery sequence.
        Real VISA discovery for oscilloscope, placeholders for other devices.
        """
        self._connection_stage = "Power Supply"
        if self.instrument_registry is not None:
            from devices.apx_analyzer import APX_SESSION_OWNER
            if getattr(APX_SESSION_OWNER, "_registry", None) is not self.instrument_registry:
                APX_SESSION_OWNER.bind_registry(self.instrument_registry)
        time.sleep(0.5)
        if self._shutdown_requested():
            return
        
        # ===== POWER SUPPLY (REAL VISA DISCOVERY) =====
        self.log_signal.emit("Searching for Power Supply...", False)
        psu_ch3_ready = False
        
        # ── Fresh VISA state before every discovery run ──────────────────
        reused_psu = self._reuse_published_psu()
        if reused_psu is not None:
            connection, inst = reused_psu
            found = True
            self.log_signal.emit(
                f"Reusing the published Power Supply session at {connection or 'saved resource'}.", False,
            )
        else:
            try:
                found, connection, inst = discover_power_supply(
                    lambda msg, err: self.log_signal.emit(msg, err),
                    self.claimed_visa_resources
                )
            except Exception as exc:
                found, connection, inst = False, None, None
                self.log_signal.emit(
                    f"Power Supply discovery exception: {type(exc).__name__}: {exc}", True,
                )

        if found:
            from devices import power_supply as _psu_module
            if self.resource_managers.get("psu") is None:
                self.resource_managers["psu"] = getattr(_psu_module, "_rm", None)
            previous_psu = self.psu_inst
            selected_psu = self.publish_psu_session(
                inst, "initial PSU discovery", resource_name=connection,
                resource_manager=self.resource_managers["psu"],
            )
            if previous_psu is not None and previous_psu is not selected_psu:
                self.previous_psu_inst = previous_psu
            if selected_psu is not inst:
                try:
                    inst.close()
                except Exception:
                    pass
                inst = selected_psu
            self.log_signal.emit("Power Supply connected ✓", False)

            if self._shutdown_requested():
                print("[CONNECTION] Shutdown requested; PSU session retained without enabling CH3", flush=True)
                return

            # ✅ Turn on CH3 at 5V / 1A immediately after PSU is found
            psu_ch3_ready = self._initialize_psu_ch3(inst)
            crash_event(
                "CONNECTION_PSU_CH3_INITIALIZATION_RESULT",
                registry=self.instrument_registry, owner=self,
                resource_name=connection,
                command_sequence=("SYST:REM", ":SOUR3:VOLT 5.0", ":SOUR3:CURR 1.0", ":OUTP CH3,ON"),
                success=psu_ch3_ready, output_readback_performed=False,
            )

        else:
            self.device_status["PSU (Power Supply)"] = False
            self.log_signal.emit("Power Supply not detected", True)

        if self._shutdown_requested():
            return

        # ===== UNIVERSAL VISA SCAN (DMM + OSCILLOSCOPE) =====
        self._connection_stage = "Instrument scan (DMM and Oscilloscope)"
        self.log_signal.emit("Scanning VISA resources for instruments...", False)

        try:
            devices = scan_all_instruments(
                lambda msg, err: self.log_signal.emit(msg, err),
                skip_resources=self.claimed_visa_resources
            )
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            self.log_signal.emit(f"DMM discovery exception: {detail}", True)
            self.log_signal.emit(f"Oscilloscope discovery exception: {detail}", True)
            devices = {}
        shared_scan_manager = devices.pop("_resource_manager", None)
        if self._shutdown_requested():
            self._close_unpublished_scan_results(devices, shared_scan_manager)
            return
        self.resource_managers["shared_scan"] = shared_scan_manager
        self.device_identities = {}
        # ── Close stale DMM handle before fresh discovery ─────────────────
        # ===== DMM =====
        from core import dmm_reader
        self._publish_scanned_session(
            "dmm", "dmm_connection", devices.get("dmm"),
            identity=devices.get("dmm_identity"),
            resource_manager=self.resource_managers["shared_scan"],
            resource_manager_owner="ConnectionWorker VISA scan",
            io_lock=dmm_reader._dmm_lock,
        )
        if not self.device_status["DMM (Digital Multimeter)"]:
            self.log_signal.emit("No DMM detected", True)
            
        # ── Close stale oscilloscope handle before fresh discovery ────────
        # ===== OSCILLOSCOPE =====
        from devices.oscilloscope_connection import OSC_IO_LOCK
        self._publish_scanned_session(
            "oscilloscope", "oscilloscope_connection", devices.get("oscilloscope"),
            identity=devices.get("oscilloscope_identity"),
            resource_manager=self.resource_managers["shared_scan"],
            resource_manager_owner="ConnectionWorker VISA scan",
            io_lock=OSC_IO_LOCK,
        )
        self.oscilloscope_found = self.device_status["Oscilloscope"]
        if not self.device_status["Oscilloscope"]:
            self.log_signal.emit("No oscilloscope detected", True)


        if self._shutdown_requested():
            return


        # ===== AUDIO ANALYZER (APX525) =====
        self._connection_stage = "Audio Analyzer"
        self.log_signal.emit("Searching for Audio Analyzer (APx525)...", False)
        print(
            "Checking APx software/API session; a first launch can take several seconds...",
            flush=True,
        )

        apx_reason = "APx automation session was not initialized"
        try:
            found, connection = connect_apx(None)
        except Exception as exc:
            found, connection = False, None
            apx_reason = f"{type(exc).__name__}: {exc}"
            self.log_signal.emit(f"Audio Analyzer connection exception: {apx_reason}", True)
        if self._shutdown_requested():
            return
        if found:
            apx_reason = (
                "automation API session ready; physical analyzer presence is "
                "not independently exposed by the installed APx API"
            )
        else:
            self.log_signal.emit(
                "APx initial connection did not pass validation; running the shared "
                "session recovery before completing the connection phase.", False,
            )
            # Device Monitor does not exist yet during Connection Screen, so
            # give APx one additional bounded recovery cycle here. This is
            # especially important when the first launch exposes demo mode
            # while the USB analyzer is still enumerating.
            for attempt in range(1, 3):
                if self.isInterruptionRequested():
                    apx_reason = "APx connection recovery cancelled"
                    break
                try:
                    found, connection, apx_reason = reconnect_apx_session(
                        should_abort=self.isInterruptionRequested,
                        force_refresh=(attempt == 1),
                    )
                except Exception as exc:
                    found, connection = False, None
                    apx_reason = f"{type(exc).__name__}: {exc}"
                if found:
                    break
                self.log_signal.emit(
                    f"APx connection recovery attempt {attempt}/2 failed: {apx_reason}", True,
                )

        if found:
            self.apx_connection = connection
            self.device_status["Audio Analyzer"] = True
            self.log_signal.emit("APx launched successfully ✓", False)
            self.log_signal.emit("Audio Analyzer connected ✓", False)
        else:
            self.apx_connection = get_apx()
            self.device_status["Audio Analyzer"] = False
            self.log_signal.emit(f"Audio Analyzer unavailable: {apx_reason}", True)

        
        # ===== MICROCONTROLLER =====
        self._connection_stage = "Microcontroller"
        self.log_signal.emit("Searching for ISTJ controller…", False)
        if self._shutdown_requested():
            return
        if psu_ch3_ready:
            try:
                self.device_status["Microcontroller"] = discover_microcontroller(
                    lambda msg, err: self.log_signal.emit(msg, err),
                    abort_event=self._shutdown_event,
                )
            except Exception as exc:
                self.device_status["Microcontroller"] = False
                self.log_signal.emit(
                    f"Microcontroller discovery exception: {type(exc).__name__}: {exc}", True,
                )
            crash_event(
                "CONNECTION_ISTJ_SYNC_RESULT", registry=self.instrument_registry, owner=self,
                success=self.device_status["Microcontroller"],
                reason="SYNC discovery completed" if self.device_status["Microcontroller"]
                else "ISTJ discovery or valid SYNC response failed",
            )
        else:
            self.device_status["Microcontroller"] = False
            crash_event(
                "CONNECTION_ISTJ_SYNC_SKIPPED", registry=self.instrument_registry, owner=self,
                reason="PSU CH3 channel-specific initialization did not complete",
            )
            self.log_signal.emit(
                "ISTJ discovery skipped because PSU CH3 readiness was not confirmed.", True
            )

        
        # All devices connected
        all_connected = all(self.device_status.values())
        unavailable = [name for name, ready in self.device_status.items() if not ready]
        if unavailable:
            self.log_signal.emit(
                "Connection phase blocked; readiness conditions failed for: "
                + ", ".join(unavailable), True,
            )
        else:
            self.log_signal.emit(
                "Connection phase passed: all required device sessions are ready "
                "(APx physical hardware presence remains unverified by its installed API).",
                False,
            )
        self.connection_complete.emit(all_connected)                       

    def _initialize_psu_ch3(self, inst):
        """
        After PSU discovery: turn on CH3 at 5V / 1A.
        Called immediately after a successful PSU connection.
        """
        try:
            self.log_signal.emit("Initializing PSU — enabling CH3 (5V / 1A)...", False)
            commands = (
                "SYST:REM",
                ":SOUR3:VOLT 5.0",
                ":SOUR3:CURR 1.0",
                ":OUTP CH3,ON",
            )
            with self.psu_lock:
                for command in commands:
                    try:
                        inst.write(command)
                    except Exception as exc:
                        raise RuntimeError(
                            f"PSU rejected command {command!r}: {type(exc).__name__}: {exc}"
                        ) from exc

            self.log_signal.emit("PSU CH3 ON: 5V / 1A ✓", False)
            return True

        except Exception as e:
            self.log_signal.emit(f"PSU CH3 initialization failed: {e}", True)
            return False

    def _retire_owned_registry_session(self, key, handle):
        """Clear only a registry entry still owned by this worker handle."""
        registry = self.instrument_registry
        if registry is None or handle is None:
            return
        current = registry.get(key)
        if current.handle is not handle:
            return
        registry.mark_disconnected(
            key, "ConnectionWorker reset replacing session",
            expected_generation=current.generation, clear_handle=True,
            source="ConnectionWorker reset",
        )
        if key == "dmm":
            try:
                from core import dmm_reader
                with dmm_reader._dmm_lock:
                    if dmm_reader._dmm is handle:
                        dmm_reader._dmm = None
            except Exception:
                pass

    def reset(self):
        """Call this before re-running discovery on reconnect."""
        self.claimed_visa_resources.clear()
        # Preserve the shared PSU session over automatic retries. Clearing it
        # here used to leave CH3 energized while removing the only published
        # handle that application shutdown could use to turn it off.
        self._psu_shutdown_verified_off = False
        # Close and clear all instrument handles so retry gets fresh instances
        if self.dmm_connection:
            old_dmm = self.dmm_connection
            self._retire_owned_registry_session("dmm", old_dmm)
            try:
                old_dmm.close()
            except Exception:
                pass
            self.dmm_connection = None

        if self.oscilloscope_connection:
            old_scope = self.oscilloscope_connection
            self._retire_owned_registry_session("oscilloscope", old_scope)
            try:
                old_scope.close()
            except Exception:
                pass
            self.oscilloscope_connection = None

        # APx is application-wide and is not reset with per-attempt state.
        self.apx_connection = get_apx()
        self.device_status = {k: False for k in self.device_status}
        self.device_status["PSU (Power Supply)"] = self.psu_inst is not None
