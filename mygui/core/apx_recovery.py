"""
apx_recovery.py — APx500 crash / disconnect recovery coordinator.

When any APx operation raises SystemUnstableError or a COM/remoting error:

  1. Popup  → "Click Close on the APx error dialog, then OK here"
  2. Popup  → "Is APx powered on?" (yes / no)
  3. Reuse a healthy API session or launch only if APx is not running
  4. Restore last generator state (level + frequency)
  5. Popup  → "APx reconnected – click OK to resume"
  6. Retry the failed operation (read or generator call)

Also wraps generator_control so the last generator state is always
tracked and can be restored after a reconnect.

Install order in start_test():
  install_tuning_hooks(screen)    ← tuning layer  (inner)
  install_apx_recovery_hooks(screen)  ← recovery layer (outer)

Remove order in remove_tuning_hooks():
  remove_apx_recovery_hooks()     ← outer first
  … then restore tuning originals
"""

import time
import sys


def _worker_diagnostic(screen, message, error=False):
    """Keep detailed recovery state in the terminal, outside Running Logs."""
    line = f"[{time.strftime('%H:%M:%S')}] [APX RECOVERY]{' ERROR' if error else ''} {message}"
    # Windows terminals may use cp1252 even though APx recovery messages carry
    # Unicode symbols. Preserve the diagnostic and avoid masking the recovery
    # result with a console-encoding exception.
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(line.encode(encoding, errors="replace").decode(encoding, errors="replace"))
import threading
import devices.apx_analyzer as _apx_module

from PyQt5.QtCore  import QTimer, Qt
from PyQt5.QtWidgets import (
    QApplication, QDialog, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QFrame
)
from PyQt5.QtGui import QFont

# ── module-level state ────────────────────────────────────────────────────────
_active_screen        = None
_coordinator          = None
_original_read_apx    = None   # points at whichever fn was current when we installed
_original_gen_control = None
_recovery_in_progress = False

# Last known generator state — restored after reconnect
_last_gen_state = {
    "level": None,       # last successfully applied value
    "frequency": None,   # last successfully applied value
    "confirmed_state": None,
    "requested_level": None,
    "requested_frequency": None,
    "requested_state": None,
    # State required by the active workflow step. This is deliberately
    # separate from the last command/readback: tuning can require ON even
    # though the preceding meter operation finished with the generator OFF.
    "required_state": None,
}
_generator_context_lock = threading.RLock()


def set_generator_requirement(state):
    """Publish the generator state required by the current workflow step."""
    if state not in (None, "on", "off"):
        raise ValueError("generator requirement must be 'on', 'off', or None")
    with _generator_context_lock:
        _last_gen_state["required_state"] = state
    try:
        _apx_module.APX_SESSION_OWNER.update(
            operation_required_generator_state=state,
        )
    except AttributeError:
        pass


def clear_generator_requirement():
    set_generator_requirement(None)

# Strings that mean "APx crashed / COM channel lost" (not just a bad reading)
_CRASH_SIGNALS = (
    "SystemUnstableError",
    "APError",
    "APException",
    "The system has encountered an error",
    "TrackingServerSink",
    "RemotingException",
    "COMException",
    "connection to the instrument was lost",
    "RPC",
    "PrivateInvoke",
    "SocketException",
    "connection reset",
    "connection was forcibly closed",
    "transport connection",
)


def _is_apx_crash(exc: Exception) -> bool:
    msg = str(exc)
    return any(s in msg for s in _CRASH_SIGNALS)


def _serialized_recovery(operation):
    """Serialize APx recovery without holding the instrument lock over dialogs."""
    def wrapped(*args, **kwargs):
        with _apx_module.APX_RECOVERY_LOCK:
            return operation(*args, **kwargs)
    return wrapped


# =============================================================================
# Coordinator — all Qt / popup work on the main thread via QTimer
# =============================================================================

class APxRecoveryCoordinator:
    """
    Shows blocking modal dialogs from a background thread by posting
    requests to the main thread via a 50 ms QTimer.
    """

    def __init__(self, screen):
        self.screen = screen
        self._req_event  = threading.Event()
        self._done_event = threading.Event()
        self._title   = ""
        self._msg     = ""
        self._kind    = "ok"     # "ok" or "yes_no"
        self._result  = "ok"

        self._timer = QTimer()
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    # ── background-thread API ────────────────────────────────────────────
    def show_and_wait(self, title: str, msg: str, kind: str = "ok") -> str:
        """Wait for an operator choice, but let test abort cancel the wait."""
        if getattr(self.screen, "abort_event", None) is not None and self.screen.abort_event.is_set():
            return "aborted"
        self._title = title
        self._msg   = msg
        self._kind  = kind
        self._result = "aborted"
        self._done_event.clear()
        self._req_event.set()
        while not self._done_event.wait(0.1):
            if getattr(self.screen, "abort_event", None) is not None and self.screen.abort_event.is_set():
                self._req_event.clear()
                self._result = "aborted"
                self._done_event.set()
                break
        return self._result

    def stop(self):
        self._timer.stop()

    # ── main-thread poll ─────────────────────────────────────────────────
    def _tick(self):
        if not self._req_event.is_set():
            return
        self._req_event.clear()
        if getattr(self.screen, "abort_event", None) is not None and self.screen.abort_event.is_set():
            self._result = "aborted"
            self._done_event.set()
            return
        self._build_and_exec_dialog()

    def _build_and_exec_dialog(self):
        if getattr(self.screen, "abort_event", None) is not None and self.screen.abort_event.is_set():
            self._result = "aborted"
            self._done_event.set()
            return
        dlg = QDialog(self.screen)
        dlg.setWindowTitle(self._title)
        dlg.setMinimumWidth(480)
        dlg.setWindowFlags(
            dlg.windowFlags()
            | Qt.WindowStaysOnTopHint
            | Qt.CustomizeWindowHint
            | Qt.WindowTitleHint
        )
        dlg.setModal(True)

        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(14)

        icon_lbl = QLabel("⚠")
        icon_lbl.setFont(QFont("Arial", 30))
        icon_lbl.setAlignment(Qt.AlignCenter)
        icon_lbl.setStyleSheet("color: #d32f2f;")
        lay.addWidget(icon_lbl)

        title_lbl = QLabel(f"<b>{self._title}</b>")
        title_lbl.setTextFormat(Qt.RichText)
        title_lbl.setAlignment(Qt.AlignCenter)
        title_lbl.setFont(QFont("Arial", 11))
        lay.addWidget(title_lbl)

        sep1 = QFrame(); sep1.setFrameShape(QFrame.HLine)
        sep1.setStyleSheet("color:#e0e0e0;"); lay.addWidget(sep1)

        msg_lbl = QLabel(self._msg)
        msg_lbl.setWordWrap(True)
        msg_lbl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        msg_lbl.setFont(QFont("Arial", 10))
        msg_lbl.setStyleSheet("color:#333; padding:4px;")
        lay.addWidget(msg_lbl)

        sep2 = QFrame(); sep2.setFrameShape(QFrame.HLine)
        sep2.setStyleSheet("color:#e0e0e0;"); lay.addWidget(sep2)

        btn_row = QHBoxLayout(); btn_row.setSpacing(12)

        if self._kind == "yes_no":
            yes_btn = QPushButton("✔  Yes — APx is Ready")
            yes_btn.setMinimumHeight(42)
            yes_btn.setFont(QFont("Arial", 10, QFont.Bold))
            yes_btn.setStyleSheet(
                "QPushButton{background:#2e7d32;color:white;border:none;"
                "border-radius:4px;padding:8px 16px;font-weight:bold}"
                "QPushButton:hover{background:#1b5e20}"
            )
            yes_btn.clicked.connect(
                lambda: (setattr(self, "_result", "yes"), dlg.accept())
            )

            no_btn = QPushButton("✘  No — APx is OFF")
            no_btn.setMinimumHeight(42)
            no_btn.setFont(QFont("Arial", 10, QFont.Bold))
            no_btn.setStyleSheet(
                "QPushButton{background:#d32f2f;color:white;border:none;"
                "border-radius:4px;padding:8px 16px;font-weight:bold}"
                "QPushButton:hover{background:#b71c1c}"
            )
            no_btn.clicked.connect(
                lambda: (setattr(self, "_result", "no"), dlg.accept())
            )
            btn_row.addWidget(yes_btn)
            btn_row.addWidget(no_btn)

        else:   # "ok"
            ok_btn = QPushButton("OK")
            ok_btn.setMinimumHeight(42)
            ok_btn.setMinimumWidth(140)
            ok_btn.setFont(QFont("Arial", 10, QFont.Bold))
            ok_btn.setStyleSheet(
                "QPushButton{background:#1a5da8;color:white;border:none;"
                "border-radius:4px;padding:8px 20px;font-weight:bold}"
                "QPushButton:hover{background:#154a8a}"
            )
            ok_btn.clicked.connect(
                lambda: (setattr(self, "_result", "ok"), dlg.accept())
            )
            btn_row.addWidget(ok_btn)

        lay.addLayout(btn_row)
        self._active_dialog = dlg
        dlg.exec_()
        self._active_dialog = None
        if getattr(self.screen, "abort_event", None) is not None and self.screen.abort_event.is_set():
            self._result = "aborted"
        self._done_event.set()


# =============================================================================
# Recovery flow  (runs entirely on the background test thread)
# =============================================================================

@_serialized_recovery
def _run_apx_recovery(
    screen, is_junction_box: bool, *, failed_generator_request=None,
    measurement_interrupted=False, interrupted_step=False,
) -> bool:
    coord = _coordinator
    if coord is None:
        return False

    # ── WAIT FOR PSU FIRST — if PSU disconnect happened simultaneously ────
    psu_ready = getattr(screen, "_psu_ready_event", None)
    if psu_ready is not None and not psu_ready.is_set():
        _worker_diagnostic(screen, 
            "⏸ APx recovery waiting for PSU reconnect to complete first…", False
        )
        psu_ready.wait(timeout=300)
        if getattr(screen, "abort_event", None) and screen.abort_event.is_set():
            return False
        _worker_diagnostic(screen, "▶ PSU ready — proceeding with APx recovery.", False)

    # ── STEP 1: ask operator to dismiss the APx error dialog ─────────────
    coord.show_and_wait(
        "⚠ APx500 Error Detected",
        "The Audio Analyser (APx500) has encountered an error or lost connection.\n\n"
        "Please:\n"
        "  1.  Look at the APx500 application window.\n"
        "  2.  Click  'Close'  on the APx error popup that appeared there.\n"
        "  3.  Click  OK  here once you have dismissed it.",
        "ok",
    )
    if screen.abort_event.is_set():
        return False

    # ── STEP 2: confirm APx is powered on ────────────────────────────────
    answer = coord.show_and_wait(
        "APx500 Power Check",
        "Is the APx500 Audio Analyser powered ON and the front-panel\n"
        "POWER light is lit?\n\n"
        "Please make sure APx500 Audio Analyser is connected to the PC via USB .\n\n"
        "Click  'Yes – APx is Ready'  to proceed with reconnection.\n"
        "Click  'No – APx is OFF'  if you need to power it on first.",
        "yes_no",
    )
    if screen.abort_event.is_set() or answer == "aborted":
        return False

    if answer == "no":
        coord.show_and_wait(
            "⏳ Please Power On APx500",
            "Please:\n"
            "  1.  Power on the APx500 Audio Analyser.\n"
            "  2.  Please make sure APx500 Audio Analyser is connected to the PC via USB .\n"
            "  3.  Wait until the instrument has fully booted.\n"
            "  4.  Click OK when it is ready.",
            "ok",
        )
        if screen.abort_event.is_set():
            return False

    # STEP 3: safe APx session reuse or verified fresh launch
    from devices.apx_analyzer import (
        reconnect_apx_session, configure_apx, configure_apx_jb,
    )

    MAX_ATTEMPTS = 3
    recovered = False
    for attempt in range(1, MAX_ATTEMPTS + 1):
        _worker_diagnostic(screen, 
            f"🔄 APx recovery attempt {attempt}/{MAX_ATTEMPTS}…", True
        )
        try:

            success, _session, connect_reason = reconnect_apx_session(
                force_refresh=True,
                should_abort=lambda: screen.abort_event.is_set(),
            )
            if not success:
                _worker_diagnostic(screen, 
                    f"  Attempt {attempt}: automation session unavailable: {connect_reason}", True
                )
                continue

            _worker_diagnostic(screen, f"  Attempt {attempt}: APx session available ✓", False)

            if is_junction_box:
                cfg_ok = configure_apx_jb(screen)
                cfg_label = "Junction Box (600 Ω)"
            else:
                cfg_ok = configure_apx(screen)
                cfg_label = "Station Box (50 Ω)"

            if cfg_ok:
                _worker_diagnostic(screen, 
                    f"  APx configured for {cfg_label} ✓", False
                )
                recovered = True
                break
            else:
                _worker_diagnostic(screen, 
                    f"  Attempt {attempt}: configure returned False", True
                )

        except Exception as exc:
            _worker_diagnostic(screen, 
                f"  Attempt {attempt} exception: {exc}", True
            )

        # honour abort between attempts
        for _ in range(30):
            if screen.abort_event.is_set():
                return False
            time.sleep(0.1)

    if not recovered:
        coord.show_and_wait(
            "❌ APx500 Recovery Failed",
            f"APx500 could not be reconnected after {MAX_ATTEMPTS} attempts.\n\n"
            "The test will now be aborted.\n"
            "Please check the APx500 connection and restart the test.",
            "ok",
        )
        screen.abort_event.set()
        return False

    # Resolve the active operation's required state independently from the
    # last measurement cleanup or generator command state.
    with _generator_context_lock:
        gs = _last_gen_state.copy()
    target_state = gs.get("required_state")
    if getattr(getattr(screen, "abort_event", None), "is_set", lambda: False)():
        _worker_diagnostic(screen, "Abort is active; skipping generator restoration.", False)
        return False
    try:
        from devices.apx_analyzer import read_generator_state

        # Restore setpoints before enabling output, so a resumed live tuning
        # read sees the frequency and level belonging to its active step.
        if gs["level"] is not None or gs["frequency"] is not None:
            _worker_diagnostic(screen,
                f"🔁 Restoring generator level/frequency: {gs['level']} @ {gs['frequency']} Hz", False
            )
            _original_gen_control(screen, level=gs["level"], frequency=gs["frequency"])

        if target_state is None and measurement_interrupted:
            # A meter operation can fail between its internal ON and OFF
            # operations. Its required terminal condition is OFF.
            if _original_gen_control is None:
                raise RuntimeError("APx generator controller is unavailable")
            _original_gen_control(screen, state="off")
            if read_generator_state() is not False:
                raise RuntimeError("APx generator OFF was not confirmed after measurement recovery")
            target_state = "off"
        elif target_state is None and failed_generator_request is not None:
            # Query the new session to resolve an ambiguous command. Correct a
            # failed OFF only when the query proves that output remains ON.
            actual_on = read_generator_state()
            target_state = "on" if actual_on else "off"
            if failed_generator_request == "off" and actual_on:
                if _original_gen_control is None:
                    raise RuntimeError("APx generator controller is unavailable")
                _original_gen_control(screen, state="off")
                if read_generator_state() is not False:
                    raise RuntimeError("APx generator OFF was not confirmed after failed OFF request")
                target_state = "off"
        else:
            actual_on = read_generator_state()
            if target_state is None:
                # A failed ON/OFF request is ambiguous; current readback is
                # authoritative unless OFF must be corrected below.
                if failed_generator_request is not None:
                    target_state = "on" if actual_on else "off"
                    if failed_generator_request == "off" and actual_on:
                        target_state = "off"
                else:
                    target_state = gs["confirmed_state"] or ("on" if actual_on else "off")
            wanted = target_state == "on"
            if actual_on != wanted:
                if _original_gen_control is None:
                    raise RuntimeError("APx generator controller is unavailable")
                _original_gen_control(screen, state=target_state)
                actual_on = read_generator_state()
            if actual_on != wanted:
                raise RuntimeError(
                    f"APx generator state verification failed: wanted {target_state}, read {actual_on}"
                )
    except Exception as exc:
        _worker_diagnostic(screen, f"⚠ Generator state could not be safely established: {exc}", True)
        abort_event = getattr(screen, "abort_event", None)
        if abort_event is not None:
            abort_event.set()
        return False

    _last_gen_state["confirmed_state"] = target_state
    # ── STEP 5: success popup ─────────────────────────────────────────────
    if interrupted_step:
        success_message = (
            "The Audio Analyzer session has been recovered and configured.\n\n"
            "The interrupted operation has an ambiguous result and will not be repeated. "
            "This test run will stop safely.\n\nClick OK to continue."
        )
    else:
        success_message = (
            "The Audio Analyzer has been reconnected and configured.\n\n"
            "The test will now resume from the point where it stopped.\n\n"
            "Click OK to continue."
        )
    coord.show_and_wait("✅ APx500 Reconnected", success_message, "ok")

    _worker_diagnostic(screen, "✅ APx500 recovery complete — resuming test.", False)
    return True


# =============================================================================
# Wrappers
# =============================================================================

def _make_read_apx_wrapper(wrapped_fn):
    """Recover transport loss, then retry the interrupted measurement once."""
    def _wrapped(screen, label="Audio Analyser Reading",
                 min_v=None, max_v=None, max_thd=None,
                 unit="vrms", offset_vrms=None):
        global _recovery_in_progress
        _last_gen_state["requested_state"] = "measurement"
        _last_gen_state["confirmed_state"] = None
        try:
            result = wrapped_fn(screen, label, min_v, max_v, max_thd, unit, offset_vrms)
            if result is not None:
                # Meter cleanup sends OFF without physical readback.
                _last_gen_state["confirmed_state"] = None
            return result
        except Exception as exc:
            if not _is_apx_crash(exc):
                raise
            if getattr(screen, "abort_event", None) and screen.abort_event.is_set():
                return {"value": None, "observation": "APX COMMUNICATION FAILURE DURING ABORT", "result": "FAIL"}
            if _recovery_in_progress:
                raise

            _recovery_in_progress = True
            try:
                is_jb = getattr(screen, "is_junction_box_mode", lambda: False)()
                recovered = _run_apx_recovery(
                    screen, is_junction_box=is_jb, measurement_interrupted=True,
                )
                if not recovered:
                    return {
                        "value": None,
                        "observation": "APX COMMUNICATION FAILURE: recovery failed",
                        "result": "FAIL",
                    }
                # A meter read is safe to repeat once the recovery flow has
                # positively restored generator OFF. Run the same configured
                # operation with the original arguments and return its real
                # measurement to the original caller.
                _last_gen_state["confirmed_state"] = "off"
                try:
                    result = wrapped_fn(screen, label, min_v, max_v, max_thd, unit, offset_vrms)
                except Exception as retry_exc:
                    abort_event = getattr(screen, "abort_event", None)
                    if abort_event is not None:
                        abort_event.set()
                    if _is_apx_crash(retry_exc):
                        return {
                            "value": None,
                            "observation": "APX COMMUNICATION FAILURE: measurement retry failed",
                            "result": "FAIL",
                        }
                    raise
                if result is not None:
                    _last_gen_state["confirmed_state"] = None
                return result
            finally:
                _recovery_in_progress = False
    return _wrapped


def _make_gen_control_wrapper(original_fn):
    """Recover and resume the requested generator operation safely."""
    def _wrapped(screen, level=None, frequency=None, state=None, gen_scale=None):
        global _recovery_in_progress
        requested_state = state.lower() if isinstance(state, str) else state
        if level is not None:
            _last_gen_state["requested_level"] = level
        if frequency is not None:
            _last_gen_state["requested_frequency"] = frequency
        if state is not None:
            _last_gen_state["requested_state"] = requested_state

        try:
            result = original_fn(
                screen, level=level, frequency=frequency,
                state=state, gen_scale=gen_scale,
            )
            if level is not None:
                _last_gen_state["level"] = level
            if frequency is not None:
                _last_gen_state["frequency"] = frequency
            if requested_state == "on":
                # generator_control returns the actual On readback for ON.
                _last_gen_state["confirmed_state"] = "on" if result is True else "off"
            elif requested_state == "off":
                # OFF is command-only; resolve physical state with readback
                # when recovery is needed instead of treating the write as proof.
                _last_gen_state["confirmed_state"] = None
            return result
        except Exception as exc:
            if not _is_apx_crash(exc):
                raise
            if getattr(screen, "abort_event", None) and screen.abort_event.is_set():
                return False
            if _recovery_in_progress:
                raise

            _recovery_in_progress = True
            if requested_state in ("on", "off"):
                _last_gen_state["confirmed_state"] = None
            try:
                is_jb = getattr(screen, "is_junction_box_mode", lambda: False)()
                recovered = _run_apx_recovery(
                    screen, is_junction_box=is_jb,
                    failed_generator_request=requested_state,
                )
                if recovered:
                    # Reapply the exact requested setpoints first. These
                    # setters are idempotent and may have failed midway
                    # through a combined level/frequency/state request.
                    if level is not None or frequency is not None:
                        original_fn(
                            screen, level=level, frequency=frequency,
                            state=None, gen_scale=gen_scale,
                        )
                        if level is not None:
                            _last_gen_state["level"] = level
                        if frequency is not None:
                            _last_gen_state["frequency"] = frequency

                    if requested_state in ("on", "off"):
                        # Resolve ambiguous ON/OFF through readback. Correct only
                        # when the recovered instrument is not already in the
                        # requested state.
                        from devices.apx_analyzer import read_generator_state
                        actual = read_generator_state()
                        wanted = requested_state == "on"
                        if actual == wanted:
                            _last_gen_state["confirmed_state"] = requested_state
                            # generator_control's public contract reports a
                            # successful OFF command as True; the readback is
                            # used only to resolve whether the command landed.
                            return True if requested_state == "off" else actual
                        result = original_fn(
                            screen,
                            state=state, gen_scale=gen_scale,
                        )
                        if requested_state == "on":
                            actual = read_generator_state()
                            result = actual
                        if result is not False:
                            _last_gen_state["confirmed_state"] = requested_state
                        return result

                    if level is not None or frequency is not None:
                        return True
                abort_event = getattr(screen, "abort_event", None)
                if abort_event is not None:
                    abort_event.set()
                return False
            finally:
                _recovery_in_progress = False
    return _wrapped


# =============================================================================
# Public API
# =============================================================================

def install_apx_recovery_hooks(screen):
    """
    Install APx recovery wrappers.

    MUST be called AFTER install_tuning_hooks() so that the recovery layer
    sits outside the tuning layer:
        recovery_wrapper( tuning_wrapper( original_fn ) )
    """
    global _original_read_apx, _original_gen_control
    global _active_screen, _coordinator, _last_gen_state

    if _active_screen is screen and _coordinator is not None:
        _worker_diagnostic(screen, "APx recovery hooks already installed for this test screen.", False)
        return

    if _coordinator is not None or _original_read_apx is not None or _original_gen_control is not None:
        remove_apx_recovery_hooks()

    _active_screen = screen
    # Generator intent belongs to one test run; do not carry it across screens.
    _last_gen_state = {
        "level": None, "frequency": None, "confirmed_state": None,
        "requested_level": None, "requested_frequency": None,
        "requested_state": None, "required_state": None,
    }

    if _coordinator is not None:
        _coordinator.stop()
    _coordinator = APxRecoveryCoordinator(screen)
    try:
        _apx_module.APX_SESSION_OWNER.update(operation_required_generator_state=None)
    except AttributeError:
        pass

    def _recover_guarded_operation(error, operation_name, context):
        _worker_diagnostic(
            screen,
            f"Guarded APx API operation failed ({operation_name}): {type(error).__name__}: {error}",
            True,
        )
        return _run_apx_recovery(
            screen,
            is_junction_box=getattr(screen, "is_junction_box_mode", lambda: False)(),
        )

    _apx_module.register_apx_recovery_handler(_recover_guarded_operation)

    # ── read_apx_meter ─────────────────────────────────────────────────────
    # At this point _apx_module.read_apx_meter may already be tuning-wrapped.
    # We wrap whatever is current (tuning-wrapped or original).
    _original_read_apx = _apx_module.read_apx_meter
    recovery_read = _make_read_apx_wrapper(_original_read_apx)
    _apx_module.read_apx_meter = recovery_read

    # Patch test-module local bindings that were already patched by tuning hooks
    import sys
    for mod in list(sys.modules.values()):
        if mod is None or mod is _apx_module:
            continue
        if getattr(mod, "read_apx_meter", None) is _original_read_apx:
            try:
                setattr(mod, "read_apx_meter", recovery_read)
            except Exception:
                pass

    # ── generator_control ──────────────────────────────────────────────────
    _original_gen_control = _apx_module.generator_control
    recovery_gen = _make_gen_control_wrapper(_original_gen_control)
    _apx_module.generator_control = recovery_gen

    import sys
    for mod in list(sys.modules.values()):
        if mod is None or mod is _apx_module:
            continue
        if getattr(mod, "generator_control", None) is _original_gen_control:
            try:
                setattr(mod, "generator_control", recovery_gen)
            except Exception:
                pass

    _worker_diagnostic(screen, "APx recovery hooks installed (read + generator)", False)


def remove_apx_recovery_hooks():
    """
    Restore functions to what they were before install_apx_recovery_hooks().
    Call this BEFORE remove_tuning_hooks() so the chain is unwound correctly.
    """
    global _original_read_apx, _original_gen_control
    global _active_screen, _coordinator

    if _coordinator is not None:
        _coordinator.stop()
        _coordinator = None
    clear_generator_requirement()
    _apx_module.register_apx_recovery_handler(None)

    import sys

    if _original_read_apx is not None:
        _apx_module.read_apx_meter = _original_read_apx
        for mod in list(sys.modules.values()):
            if mod is None or mod is _apx_module:
                continue
            if hasattr(mod, "read_apx_meter"):
                try:
                    setattr(mod, "read_apx_meter", _original_read_apx)
                except Exception:
                    pass
        _original_read_apx = None

    if _original_gen_control is not None:
        _apx_module.generator_control = _original_gen_control
        for mod in list(sys.modules.values()):
            if mod is None or mod is _apx_module:
                continue
            if hasattr(mod, "generator_control"):
                try:
                    setattr(mod, "generator_control", _original_gen_control)
                except Exception:
                    pass
        _original_gen_control = None

    _active_screen = None
