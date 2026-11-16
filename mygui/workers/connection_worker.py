from PyQt5.QtCore import QThread, pyqtSignal
from threading import RLock
import time
from devices.power_supply import discover_power_supply
from devices.microcontroller import discover_microcontroller
from devices.apx_analyzer import connect_apx, get_apx, reconnect_apx_session
from devices.visa_auto_detector import scan_all_instruments
from devices.oscilloscope import OscilloscopeConnection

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
        self.device_status = {}
        self.scope_manager = OscilloscopeConnection()
        self.psu_inst = None  # ✅ Store live PSU instance
        # Shared by the connection-time CH3 setup, Device Monitor, and the
        # Test Selection disconnect transaction for this PSU handle.
        self.psu_lock = RLock()
        self.psu_session_generation = 0
        self.psu_session_valid = False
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

    def publish_psu_session(self, handle, source="PSU session update", *,
                            resource_name=None, identity=None,
                            resource_manager=None):
        """Update the authoritative handle and notify application-level consumers."""
        with self.psu_lock:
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
            self.psu_session_changed.emit(handle, source)

    def run(self):
        """
        Execute device discovery sequence.
        Real VISA discovery for oscilloscope, placeholders for other devices.
        """
        if self.instrument_registry is not None:
            from devices.apx_analyzer import APX_SESSION_OWNER
            if getattr(APX_SESSION_OWNER, "_registry", None) is not self.instrument_registry:
                APX_SESSION_OWNER.bind_registry(self.instrument_registry)
        time.sleep(0.5)
        
        # ===== POWER SUPPLY (REAL VISA DISCOVERY) =====
        self.log_signal.emit("Searching for Power Supply...", False)
        psu_ch3_ready = False
        
        # ── Fresh VISA state before every discovery run ──────────────────
        found, connection, inst = discover_power_supply(
            lambda msg, err: self.log_signal.emit(msg, err),
            self.claimed_visa_resources
        )

        if found:
            from devices import power_supply as _psu_module
            self.resource_managers["psu"] = getattr(_psu_module, "_rm", None)
            self.publish_psu_session(
                inst, "initial PSU discovery", resource_name=connection,
                resource_manager=self.resource_managers["psu"],
            )
            self.log_signal.emit("Power Supply connected ✓", False)

            # ✅ Turn on CH3 at 5V / 1A immediately after PSU is found
            psu_ch3_ready = self._initialize_psu_ch3(inst)

        else:
            self.device_status["PSU (Power Supply)"] = False
            self.log_signal.emit("Power Supply not detected", True)

        # ===== UNIVERSAL VISA SCAN (DMM + OSCILLOSCOPE) =====
        self.log_signal.emit("Scanning VISA resources for instruments...", False)

        devices = scan_all_instruments(
            lambda msg, err: self.log_signal.emit(msg, err),
            skip_resources=self.claimed_visa_resources
        )
        self.resource_managers["shared_scan"] = devices.pop("_resource_manager", None)
        # ── Close stale DMM handle before fresh discovery ─────────────────
        if self.dmm_connection:
            try:
                self.dmm_connection.close()
            except Exception:
                pass
            self.dmm_connection = None
        # ===== DMM =====
        if devices["dmm"]:
            self.dmm_connection = devices["dmm"]
            self.device_status["DMM (Digital Multimeter)"] = True
        else:
            self.log_signal.emit("No DMM detected", True)
            self.device_status["DMM (Digital Multimeter)"] = False
            
        # ── Close stale oscilloscope handle before fresh discovery ────────
        if self.oscilloscope_connection:
            try:
                self.oscilloscope_connection.close()
            except Exception:
                pass
            self.oscilloscope_connection = None    
        # ===== OSCILLOSCOPE =====
        scope_inst = devices.get("oscilloscope")
        if scope_inst:
            self.oscilloscope_connection = scope_inst
            self.oscilloscope_found = True
            self.device_status["Oscilloscope"] = True
        else:
            self.log_signal.emit("No oscilloscope detected", True)
            self.device_status["Oscilloscope"] = False
            self.oscilloscope_found = False



        # ===== AUDIO ANALYZER (APX525) =====
        self.log_signal.emit("Searching for Audio Analyzer (APx525)...", False)

        found, connection = connect_apx(None)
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
            apx_reason = "APx automation session was not initialized"
            # Device Monitor does not exist yet during Connection Screen, so
            # give APx one additional bounded recovery cycle here. This is
            # especially important when the first launch exposes demo mode
            # while the USB analyzer is still enumerating.
            for attempt in range(1, 3):
                if self.isInterruptionRequested():
                    apx_reason = "APx connection recovery cancelled"
                    break
                found, connection, apx_reason = reconnect_apx_session(
                    should_abort=self.isInterruptionRequested,
                    force_refresh=(attempt == 1),
                )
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
        self.log_signal.emit("Searching for ISTJ controller…", False)
        if psu_ch3_ready:
            self.device_status["Microcontroller"] = discover_microcontroller(
                lambda msg, err: self.log_signal.emit(msg, err)
            )
        else:
            self.device_status["Microcontroller"] = False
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
            with self.psu_lock:
                inst.write("SYST:REM")          # enter remote control mode
                time.sleep(0.2)

                inst.write("INST:NSEL 3")       # select channel 3
                time.sleep(0.1)

                inst.write("SOUR3:VOLT 5.0")    # set voltage to 5 V
                inst.write("SOUR3:CURR 1.0")    # set current limit to 1 A

                inst.write("OUTP ON")           # enable output for CH3
                time.sleep(0.5)                 # let PSU settle
                readback = str(inst.query("OUTP? CH3")).strip().upper()
                if readback not in ("1", "ON"):
                    raise RuntimeError(f"CH3 ON was not verified (OUTP? CH3={readback!r})")

            self.log_signal.emit("PSU CH3 ON: 5V / 1A ✓", False)
            return True

        except Exception as e:
            self.log_signal.emit(f"PSU CH3 initialization failed: {e}", True)
            return False

    def reset(self):
        """Call this before re-running discovery on reconnect."""
        self.claimed_visa_resources.clear()
        # Keep the shared manager alive. A failed connection attempt has no
        # Device Monitor/test borrowers, so replace only this worker's handle.
        with self.psu_lock:
            old_psu = self.psu_inst
            self._psu_shutdown_verified_off = False
            # Clear the authoritative reference and notify Device Monitor
            # before releasing the old VISA handle. The RLock keeps listener
            # I/O out of this replacement window.
            self.publish_psu_session(None, "ConnectionWorker reset replacing PSU session")
            if old_psu is not None:
                try:
                    old_psu.close()
                except Exception:
                    pass
        # Close and clear all instrument handles so retry gets fresh instances
        if self.dmm_connection:
            try:
                self.dmm_connection.close()
            except Exception:
                pass
            self.dmm_connection = None

        if self.oscilloscope_connection:
            try:
                self.oscilloscope_connection.close()
            except Exception:
                pass
            self.oscilloscope_connection = None

        # APx is application-wide and is not reset with per-attempt state.
        self.apx_connection = get_apx()
        self.device_status = {k: False for k in self.device_status}
