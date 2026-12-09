import time
import math
import re
from contextlib import contextmanager
from datetime import datetime
from threading import Event, Lock, local, current_thread, get_ident
from core.dmm_discovery import discover_dmm
from core.terminal_logging import safe_print

# ============================================================================
# MODULE STATE
# ============================================================================
_dmm = None
_rm = None   # kept for parity with prior module; not otherwise used

# Guards actual hardware I/O (write/query) against concurrent access.
_dmm_lock = Lock()

# Guards the recovery/reconnect *sequence* itself so only one popup/reconnect
# flow ever runs at a time, no matter how many callers hit a transport error
# around the same moment (mirrors the PSU _reconnect_lock pattern).
_dmm_reconnect_lock = Lock()

# Cleared while a recovery sequence is in progress; anything that needs the
# DMM can wait on this instead of starting its own recovery.
_dmm_ready_event = Event()
_dmm_ready_event.set()

# Run All Self Tests temporarily binds these callbacks to Device Monitor's
# registry. Generic screens leave them unset and keep the legacy module API.
_run_all_session_provider = None
_run_all_session_publisher = None
_run_all_listener_state_provider = None
_operation_context = local()
_dmm_recovery_owner = None

_DMM_RETRY_ABORT_MESSAGE = (
    "The Rigol DM3068 is not responding.\n\n"
    "Please verify:\n"
    "- DMM power is ON.\n"
    "- USB-TMC cable is properly connected.\n"
    "- DMM is detected by the computer.\n\n"
    "Retry: Recover the DMM connection and repeat the interrupted measurement.\n\n"
    "Abort: Stop the test."
)


def _report_dmm_read_error(screen, label, error, voltage=False):
    kind = "voltage read" if voltage else "read"
    screen._last_dmm_transport_error = f"{type(error).__name__}: {error}"
    print(f"[DMM] {kind} error ({label}): {type(error).__name__}: {error}")
    screen.log_signal.emit(f"DMM reading failed ({label}); see terminal diagnostics.", True)


def _inspection_checkpoint_after_read(screen):
    """Pause between completed DMM readings, never inside VISA I/O."""
    pause = getattr(screen, "_inspection_pause", None)
    checkpoint = getattr(screen, "inspection_checkpoint", None)
    if pause is not None and pause.active and callable(checkpoint):
        checkpoint()


class DMMOperationAborted(Exception):
    """Raised when the operator aborts the test while DMM recovery is pending."""
    def __init__(self, message="TEST_ABORTED_BY_USER: DMM recovery aborted"):
        super().__init__(message)


def _request_test_abort(screen):
    """Route a DMM Retry/Abort decision into the screen's normal abort path."""
    event = getattr(screen, "abort_event", None)
    if event is not None:
        event.set()
    signal = getattr(screen, "_dmm_abort_requested_signal", None)
    if signal is not None:
        signal.emit()


# ============================================================================
# TRANSPORT vs MEASUREMENT ERROR CLASSIFICATION
# ============================================================================
_TRANSPORT_ERROR_TOKENS = (
    "visaioerror", "resource not found", "timeout", "not connected",
    "unable to connect", "no listeners", "vi_error", "access denied",
    "object reference", "invalid session", "session not found",
    "resource busy", "i/o operation", "device not responding",
    "invalid handle", "connection lost", "connection refused",
    "connection reset", "connection error", "no connection",
    "usb error",
)

def _abort_aware_wait(event: Event, screen, poll_interval: float = 0.1, timeout: float = 600) -> bool:
    """
    Waits on `event` in short polling increments instead of one blocking
    call, so screen.abort_event is checked continuously and Abort is
    noticed within one poll_interval instead of only after the popup is
    dismissed (or never, until thread.terminate() is forced).
    Returns True if `event` was set, False on abort or timeout.
    """
    waited = 0.0
    while True:
        if event.wait(poll_interval):
            return True
        waited += poll_interval
        if screen.abort_event.is_set():
            return False
        if waited >= timeout:
            return False


def _request_dmm_retry_or_abort(screen, message: str) -> bool:
    """Queue the existing GUI Retry/Abort popup and wait off the GUI thread."""
    response = {"value": None}
    decided = Event()

    def _complete(result, _popup):
        response["value"] = result
        decided.set()

    screen._queue_popup(
        "DMM Connection Lost", message, None, "retry_abort", None,
        callback=_complete,
    )
    if not _abort_aware_wait(decided, screen, timeout=600):
        return False
    # QDialog.Accepted is 1 (Retry); QDialog.Rejected is 0 (Abort).
    return response["value"] == 1


def _get_claimed_visa_resources(screen):
    """
    Best-effort VISA resource strings already owned by PSU/oscilloscope,
    so DMM discovery skips them (mirrors the oscilloscope's own
    claimed-resource pre-filter). Never raises; returns {} if unknown.
    """
    claimed = set()
    try:
        psu_inst = getattr(screen, "psu_inst", None)
        res = getattr(psu_inst, "resource_name", None) if psu_inst else None
        if res:
            claimed.add(res)
    except Exception:
        pass
    try:
        osc_conn = getattr(screen, "osc_conn", None)
        osc_inst = getattr(osc_conn, "instrument", None) if osc_conn else None
        res = getattr(osc_inst, "resource_name", None) if osc_inst else None
        if res:
            claimed.add(res)
    except Exception:
        pass
    return claimed

def _is_transport_error(exc: Exception) -> bool:
    """
    True only for genuine DMM connectivity/transport failures (VISA I/O
    errors, lost USB, stale/invalid session, timeouts, etc). SCPI/command
    errors, malformed responses, and value-parsing problems are NOT
    transport errors and must not trigger the retry workflow.
    """
    return any(tok in str(exc).lower() for tok in _TRANSPORT_ERROR_TOKENS)


# ============================================================================
# CONNECTION MANAGEMENT
# ============================================================================
def _close_dmm_handle(expected_handle=None, expected_generation=None):
    global _dmm, _rm
    def _diagnose_close(handle, error=None, generation=None):
        try:
            from core.crash_diagnostics import event
            event("RESOURCE_HANDLE_CLOSE_FAILED" if error else "RESOURCE_HANDLE_CLOSED",
                  resource_key="dmm", resource_generation=generation,
                  handle_type=type(handle).__name__,
                  error_type=type(error).__name__ if error else None)
        except Exception:
            pass

    with _dmm_lock:
        if _run_all_session_provider is not None:
            session = _run_all_session_provider()
            if (expected_handle is not None
                    and (session.handle is not expected_handle
                         or session.generation != expected_generation)):
                _dmm = session.handle if session.connected else None
                return False
            handle = session.handle if session.connected else None
            if handle is None:
                _dmm = None
                return False
            updated = _run_all_session_publisher(
                None,
                expected_generation=session.generation,
                resource_manager=None,
                identity=session.identity,
                error="DMM session retired after a transport failure",
            )
            if updated is None:
                current = _run_all_session_provider()
                _dmm = current.handle if current.connected else None
                return False
            if handle is not None:
                try:
                    handle.close()
                except Exception as exc:
                    _diagnose_close(handle, exc, session.generation)
                else:
                    _diagnose_close(handle, generation=session.generation)
            _dmm = None
            return True
        if expected_handle is not None and _dmm is not expected_handle:
            return False
        if _dmm is not None:
            try:
                _dmm.close()
            except Exception as exc:
                _diagnose_close(_dmm, exc, expected_generation)
            else:
                _diagnose_close(_dmm, generation=expected_generation)
            _dmm = None
            return True
        return False


def _log_recovery_message(screen, message: str, error=False):
    """Keep DMM reconnect diagnostics in the terminal; callers log results separately."""
    print(message)


def _recover_dmm(screen, context: str = "") -> bool:
    """
    Single entry point for DMM recovery. Thread-safe: only one recovery
    popup/reconnect sequence runs at a time. A concurrent caller that hits
    a failure while recovery is already underway waits abort-safely on
    _dmm_ready_event instead of showing a second popup.

    On Retry, retires the failed session and delegates discovery, Rigol
    validation, and publication to the same DMM-only helper used by
    Equipment Self Test. Returns True only after a replacement (or a
    concurrently recovered authoritative session) is available for the
    interrupted operation to retry.
    Returns False if the operator aborted the test while waiting.
    """
    global _dmm, _rm

    acquired = _dmm_reconnect_lock.acquire(blocking=False)
    if not acquired:
        # Abort-aware: previously an uninterruptible wait(timeout=600).
        _abort_aware_wait(_dmm_ready_event, screen, timeout=600)
        return _dmm is not None and not screen.abort_event.is_set()

    try:
        _dmm_ready_event.clear()

        failed_session = getattr(_operation_context, "transaction_session", None)
        with _dmm_lock:
            current_handle = _current_dmm_locked()
            current_session = (_run_all_session_provider()
                               if _run_all_session_provider is not None else None)
        failed_handle = (failed_session.handle if failed_session is not None
                         else current_handle)
        failed_generation = (failed_session.generation if failed_session is not None
                             else getattr(current_session, "generation", None))
        failed_identity = getattr(failed_session or current_session, "identity", None)
        resource_manager = getattr(failed_session or current_session, "resource_manager", None)
        if resource_manager is None:
            resource_manager = _rm
        _dmm_diagnostic(screen, "before DMM-only session recovery")

        if screen.abort_event.is_set():
            _log_recovery_message(screen, "[DMM] Recovery cancelled because test abort was requested.", True)
            return False

        print(f"[DMM] Connection lost{f' during {context}' if context else ''}.")
        print("[DMM] Waiting for operator confirmation.")
        attempt = 0
        while True:
            if screen.abort_event.is_set():
                _log_recovery_message(screen, "[DMM] Recovery cancelled because test abort was requested.", True)
                return False

            retry = _request_dmm_retry_or_abort(
                screen, _DMM_RETRY_ABORT_MESSAGE,
            )
            if screen.abort_event.is_set() or not retry:
                _log_recovery_message(screen, "[DMM] Operator aborted DMM recovery.", True)
                return False
            attempt += 1

            # Capture the manager above before retirement: registry
            # disconnection clears the handle while preserving DMM-only
            # ownership. Retire only the handle that actually failed.
            retired = _close_dmm_handle(
                expected_handle=failed_handle,
                expected_generation=failed_generation,
            ) if failed_handle is not None else True
            if failed_handle is not None and not retired:
                with _dmm_lock:
                    current = _current_dmm_locked()
                if current is not None and current is not failed_handle:
                    print("[DMM] Another recovery published a replacement session.")
                    return True
                print("[DMM] Failed DMM session could not be retired; requesting operator decision again.")
                failed_handle = current
                failed_generation = None

            with _dmm_lock:
                disconnected_session = (
                    _run_all_session_provider()
                    if _run_all_session_provider is not None else None
                )
            expected_generation = getattr(disconnected_session, "generation", None)
            recovered = _selftest_discover_rigol_usb(
                screen,
                recovery_lock_owned=True,
                attempt=attempt,
                expected_generation=expected_generation,
                expected_identity=failed_identity,
                resource_manager=resource_manager,
            )
            if recovered:
                with _dmm_lock:
                    recovered_handle = _current_dmm_locked()
                if recovered_handle is not None and recovered_handle is not failed_handle:
                    print(
                        f"[DMM] Recovered DMM session published; retrying interrupted operation "
                        f"with handle_id={id(recovered_handle)}."
                    )
                    return True
            print(f"[DMM] DMM recovery attempt {attempt} failed; asking operator again.")
            # A failed candidate is never published by the shared discovery
            # helper. Refresh the generation so the next operator retry can
            # publish against the current disconnected registry state.
            failed_handle = None
            failed_generation = None
            if _run_all_session_provider is not None:
                with _dmm_lock:
                    current_session = _run_all_session_provider()
                    expected_generation = current_session.generation
    finally:
        # Lock/event release happens FIRST and unconditionally, before any
        # logging that could itself throw — guarantees requirement that the
        # recovery lock is never left stuck.
        _dmm_ready_event.set()
        _dmm_reconnect_lock.release()
        try:
            print("[DMM] Recovery sequence ended.")
        except Exception:
            pass

import pyvisa as _pyvisa

_RIGOL_DMM_VID = "0x1AB1"   # Rigol vendor ID — matches the working candidate
                             # seen in the log: USB::0x1AB1::0x0C94::...::INSTR

# Both paths share one recovery gate. Separate gates allowed a generic DMM
# retry and a self-test discovery to open/replace sessions concurrently.
_selftest_dmm_reconnect_lock = _dmm_reconnect_lock
_selftest_dmm_ready_event = _dmm_ready_event


def bind_run_all_session(session_provider, session_publisher,
                         listener_state_provider=None):
    """Bind Run All reads to Device Monitor's authoritative DMM session."""
    global _run_all_session_provider, _run_all_session_publisher
    global _run_all_listener_state_provider, _dmm
    with _dmm_lock:
        _run_all_session_provider = session_provider
        _run_all_session_publisher = session_publisher
        _run_all_listener_state_provider = listener_state_provider
        session = session_provider()
        _dmm = session.handle if session.connected else None


def sync_run_all_session():
    """Refresh the compatibility module reference from the bound registry."""
    global _dmm
    with _dmm_lock:
        if _run_all_session_provider is None:
            return None
        session = _run_all_session_provider()
        _dmm = session.handle if session.connected else None
        return session


def unbind_run_all_session():
    """End Run All binding while retaining its final compatibility handle."""
    global _run_all_session_provider, _run_all_session_publisher
    global _run_all_listener_state_provider
    with _dmm_lock:
        if _run_all_session_provider is not None:
            session = _run_all_session_provider()
            globals()["_dmm"] = session.handle if session.connected else None
        _run_all_session_provider = None
        _run_all_session_publisher = None
        _run_all_listener_state_provider = None


def bind_instrument_registry(registry, session_publisher=None,
                             listener_state_provider=None):
    """Bind test-screen DMM operations to the application's DMM registry."""
    if registry is None:
        return False

    def publish(handle, *, expected_generation, resource_manager=None,
                identity=None, error=None):
        current = registry.get("dmm")
        if handle is None:
            return registry.mark_disconnected(
                "dmm", error or "DMM session retired after a transport failure",
                expected_generation=expected_generation, clear_handle=True,
            )
        if session_publisher is not None:
            return session_publisher(
                handle, expected_generation=expected_generation,
                resource_manager=resource_manager, identity=identity,
            )
        return registry.publish(
            "dmm", handle, resource_name=getattr(handle, "resource_name", None),
            identity=identity, resource_manager=resource_manager or current.resource_manager,
            resource_manager_owner=(current.resource_manager_owner
                                   if resource_manager is current.resource_manager
                                   else "DMM guarded recovery"),
            io_lock=_dmm_lock, expected_generation=expected_generation,
        )

    bind_run_all_session(lambda: registry.get("dmm"), publish,
                         listener_state_provider)
    return True


def _current_dmm_locked():
    """Return the current handle; caller must hold _dmm_lock."""
    global _dmm
    if _run_all_session_provider is not None:
        session = _run_all_session_provider()
        _dmm = session.handle if session.connected else None
        if getattr(_operation_context, "screen", None) is not None:
            _operation_context.transaction_session = session
    elif getattr(_operation_context, "screen", None) is not None:
        _operation_context.transaction_session = None
    return _dmm


@contextmanager
def _dmm_io_guard(screen=None):
    """Acquire DMM I/O lock cooperatively during a self-test operation."""
    screen = screen or getattr(_operation_context, "screen", None)
    if screen is None or not hasattr(screen, "abort_event"):
        _dmm_lock.acquire()
    else:
        while not _dmm_lock.acquire(timeout=0.05):
            if screen.abort_event.is_set():
                raise DMMOperationAborted()
        if screen.abort_event.is_set():
            _dmm_lock.release()
            raise DMMOperationAborted()
    try:
        yield
    finally:
        _dmm_lock.release()


def _dmm_diagnostic(screen, stage, exc=None, attempt=None, candidate=None):
    """Write failure context to the terminal without adding recovery noise to the UI log."""
    try:
        provider = _run_all_session_provider
        session = provider() if provider is not None else None
        transaction = getattr(_operation_context, "transaction_session", None)
        diagnostic_session = transaction if transaction is not None else session
        handle = diagnostic_session.handle if diagnostic_session is not None else _dmm
        listeners = (_run_all_listener_state_provider()
                     if _run_all_listener_state_provider is not None else [])
        details = [
            f"time={datetime.now().isoformat(timespec='milliseconds')}",
            f"device={getattr(screen, '_current_device_name', 'unknown')}",
            f"requester={type(screen).__name__}",
            f"operation={getattr(_operation_context, 'name', 'connection/recovery')}",
            f"stage={stage}",
            f"handle_id={id(handle) if handle is not None else None}",
            f"resource={getattr(handle, 'resource_name', None)}",
            f"registry_generation={getattr(diagnostic_session, 'generation', None)}",
            f"resource_manager_id={id(diagnostic_session.resource_manager) if diagnostic_session and diagnostic_session.resource_manager is not None else None}",
            f"visa_backend={type(getattr(diagnostic_session.resource_manager, 'visalib', None)).__name__ if diagnostic_session and diagnostic_session.resource_manager is not None else None}",
            f"listener={listeners}",
            f"recovery_owner={_dmm_recovery_owner}",
            f"attempt={attempt}",
        ]
        if candidate is not None:
            details.append(f"candidate={candidate}")
        if exc is not None:
            details.extend((
                f"exception_type={type(exc).__name__}",
                f"exception={exc!r}",
                f"exception_args={getattr(exc, 'args', None)!r}",
                f"visa_status={getattr(exc, 'error_code', None)!r}",
            ))
        print("[DMM DIAG] " + " ".join(details))
    except Exception:
        pass


def _selftest_probe_existing_handle(screen) -> bool:
    """Lightweight liveness check on the existing _dmm handle — a single
    cheap query, no close/reopen. True only if it actually answers."""
    _operation_context.status_clear_error = None
    try:
        with _dmm_io_guard(screen):
            dmm = _current_dmm_locked()
            if dmm is None:
                return False
            try:
                dmm.write("*CLS")
            except Exception as exc:
                _operation_context.status_clear_error = exc
                raise
            dmm.write(":FUNCtion:VOLTage:DC")
            time.sleep(0.1)
            dmm.query(":MEASure:VOLTage:DC?")
        print("[DMM][SELF-TEST] Existing DMM handle verified ✓")
        return True
    except Exception as e:
        # Not a failure yet — falling through to discovery is the normal
        # next step, so terminal only.
        print(f"[DMM][SELF-TEST] Existing handle unusable ({e}) — will search.")
        _dmm_diagnostic(screen, "existing-handle validation", e)
        return False


def _matches_expected_dmm(candidate_identity, expected_identity):
    """Keep recovery bound to the previously validated Rigol model/serial."""
    candidate = [part.strip().upper() for part in candidate_identity.split(",")]
    expected = ([part.strip().upper() for part in expected_identity.split(",")]
                if expected_identity else [])
    if (len(candidate) < 2 or "RIGOL" not in candidate[0]
            or not candidate[1].startswith("DM3068")):
        return False
    if len(expected) >= 3 and expected[2]:
        return len(candidate) >= 3 and candidate[2] == expected[2]
    return True


def _discover_current_dmm(screen, resource_manager=None, expected_identity=None,
                          clear_status=False):
    """Enumerate fresh VISA addresses and open only DMM-filtered candidates."""
    global _rm
    manager = resource_manager if resource_manager is not None else _rm
    if manager is None:
        try:
            manager = _pyvisa.ResourceManager()
        except Exception as exc:
            return False, f"DMM ResourceManager creation failed: {exc}", None, None
        _rm = manager

    def scan(rm):
        return discover_dmm(
            exclude_resources=_get_claimed_visa_resources(screen),
            log_fn=print, clear_status=clear_status,
            resource_manager=rm, expected_identity=expected_identity,
        )

    ok, message, handle = scan(manager)
    if not ok and message.startswith("DMM VISA error:"):
        # The DMM's manager failed enumeration. Replace only this manager;
        # no manager or handle owned by another instrument is touched.
        print(f"[DMM] Existing DMM ResourceManager failed; replacing it: {message}")
        try:
            manager = _pyvisa.ResourceManager()
        except Exception as exc:
            return False, f"DMM ResourceManager recreation failed: {exc}", None, None
        _rm = manager
        ok, message, handle = scan(manager)
    if ok:
        actual_address = getattr(handle, "resource_name", None)
        print(f"[DMM] Dynamically discovered DMM address: {actual_address}")
    elif "No Rigol DMM detected" in message or "No VISA resources" in message:
        print("[DMM] No matching Rigol DMM candidate was found in the current VISA resource list.")
    else:
        print(f"[DMM] Candidate discovery failed: {message}")
    return ok, message, handle, manager


def _selftest_discover_rigol_usb(
    screen, *, recovery_lock_owned=False, attempt=None,
    expected_generation=None, expected_identity=None,
    resource_manager=None,
) -> bool:
    """Rediscover, validate and publish a current DMM USB-TMC candidate."""
    global _dmm, _rm, _dmm_recovery_owner
    owns_lock = recovery_lock_owned
    if not owns_lock:
        owns_lock = _dmm_reconnect_lock.acquire(blocking=False)
        if not owns_lock:
            _dmm_diagnostic(screen, "waiting for another DMM recovery", attempt=attempt)
            if not _abort_aware_wait(_dmm_ready_event, screen, timeout=600):
                return False
            return _selftest_probe_existing_handle(screen)
        _dmm_ready_event.clear()
        _dmm_recovery_owner = f"{current_thread().name}:{get_ident()}"

    # Snapshot generation before discovery so a concurrent publication
    # cannot make a stale candidate appear current merely by finishing late.
    if expected_generation is None and _run_all_session_provider is not None:
        expected_generation = _run_all_session_provider().generation

    try:
        session = (_run_all_session_provider()
                   if _run_all_session_provider is not None else None)
        expected = expected_identity or (session.identity if session is not None else None)
        manager = resource_manager or (
            session.resource_manager if session is not None else None
        ) or _rm
        ok, message, candidate, manager = _discover_current_dmm(
            screen, manager, expected_identity=expected, clear_status=True,
        )
        if not ok or candidate is None:
            _dmm_diagnostic(screen, "dynamic DMM discovery", RuntimeError(message),
                            attempt=attempt)
            return False

        resource_name = getattr(candidate, "resource_name", None)
        candidate_timeout = getattr(candidate, "timeout", None)
        identity = candidate.query("*IDN?").strip()
        if not _matches_expected_dmm(identity, expected):
            _dmm_diagnostic(
                screen, "identity mismatch", attempt=attempt,
                candidate=(f"resource={resource_name} handle_id={id(candidate)} "
                           f"expected_identity={expected!r} candidate_identity={identity!r}"),
            )
            try:
                candidate.close()
            except Exception:
                pass
            return False
        if screen.abort_event.is_set():
            candidate.close()
            return False

        with _dmm_lock:
            if _run_all_session_publisher is not None:
                published = _run_all_session_publisher(
                    candidate, expected_generation=expected_generation,
                    resource_manager=manager, identity=identity,
                )
                if published is None:
                    current = _run_all_session_provider()
                    _dmm = current.handle if current.connected else None
                    try:
                        candidate.close()
                    except Exception:
                        pass
                    return current.connected
            _dmm = candidate
            _rm = manager
        print(f"[DMM][SELF-TEST] Rigol DMM verified at dynamically discovered address: {resource_name}")
        return True
    finally:
        if owns_lock and not recovery_lock_owned:
            _dmm_recovery_owner = None
            _dmm_ready_event.set()
            _dmm_reconnect_lock.release()

def ensure_dmm_connected_for_self_test(screen) -> bool:
    """
    PSU/DMM self-test-only connection path.
      1. Reuse + verify an existing handle if one exists (no forced close).
      2. Only if that fails, run a USB-only Rigol discovery (no ASRL scan,
         no probing the PSU/scope VISA resources).
      3. Only show the operator popup if step 1 AND step 2 both fail.
    Does not touch the generic _recover_dmm / discover_dmm path at all.
    """
    if _selftest_probe_existing_handle(screen):
        return True

    status_clear_error = getattr(_operation_context, "status_clear_error", None)
    if status_clear_error is not None:
        session = (_run_all_session_provider()
                   if _run_all_session_provider is not None else None)
        if session is not None and session.connected and session.handle is not None:
            if _is_transport_error(status_clear_error):
                # This is a genuine transport failure, so use the established
                # recovery path. Non-transport *CLS failures leave the active
                # authoritative handle open and report validation failure.
                return _selftest_recover_dmm(screen)
            _dmm_diagnostic(screen, "status clear (*CLS) on active session",
                            status_clear_error)
            return False

    print("[DMM][SELF-TEST] Existing DMM handle unavailable.")
    _close_dmm_handle()

    if _selftest_discover_rigol_usb(screen):
        print("[DMM][SELF-TEST] DMM ready for self-test ✓")
        return True

    # Both reuse and discovery failed — genuine failure, GUI log + popup.
    return _selftest_recover_dmm(screen)

def read_resistance_for_self_test(screen, label="Resistance", min_val=None, max_val=None):
    """Same logic/return shape as read_resistance(), routed through the
    self-test-only connect/recover path instead of the generic one."""
    try:
        raw = execute_dmm_operation_for_self_test(
            screen,
            lambda: _raw_resistance_query(clear_status=True),
            operation_name=f"{label} resistance",
        )
    except DMMOperationAborted:
        screen.log_signal.emit(f"❌ DMM unavailable — {label} not recorded", True)
        return {"value": 0, "observation": "NO DMM", "result": "FAIL"}
    except Exception as e:
        _report_dmm_read_error(screen, label, e)
        if hasattr(screen, "register_test_result"):
            screen.register_test_result("FAIL")
        return {"value": 0, "observation": "READ ERROR", "result": "FAIL"}

    try:
        measured = float(raw)
        if not math.isfinite(measured):
            raise ValueError(f"non-finite resistance measurement: {raw!r}")
        min_ohm = _to_ohms(min_val)
        max_ohm = _to_ohms(max_val)
        display_val = _format_resistance(measured)

        if min_ohm is None and max_ohm is None:
            screen.log_signal.emit(f"{label}: {display_val}", False)
            return {"value": measured, "observation": display_val, "result": "OK"}

        status = True
        if min_ohm is not None and measured < min_ohm:
            status = False
        if max_ohm is not None and measured > max_ohm:
            status = False

        range_txt = ""
        if min_ohm is not None and max_ohm is not None:
            range_txt = f"(Range {_format_resistance(min_ohm)} - {_format_resistance(max_ohm)})"
        elif min_ohm is not None:
            range_txt = f"(> {_format_resistance(min_ohm)})"
        elif max_ohm is not None:
            range_txt = f"(< {_format_resistance(max_ohm)})"

        result_text = "PASS" if status else "FAIL"
        if hasattr(screen, "register_test_result"):
            screen.register_test_result(result_text)

        screen.log_signal.emit(
            f"{label}: {display_val} {range_txt}  {result_text} {'✅' if status else '❌'}",
            not status
        )
        return {"value": measured, "observation": display_val, "result": result_text}

    except Exception as e:
        _report_dmm_read_error(screen, label, e)
        if hasattr(screen, "register_test_result"):
            screen.register_test_result("FAIL")
        return {"value": 0, "observation": "READ ERROR", "result": "FAIL"}

def _selftest_recover_dmm(screen) -> bool:
    """Use the shared operator-gated DMM recovery used by every test flow."""
    return _recover_dmm(screen, context="Equipment Self-Test measurement")


def execute_dmm_operation_for_self_test(
    screen, operation, operation_name=None,
):
    """Execute one Run All DMM operation against the registered session."""
    previous_screen = getattr(_operation_context, "screen", None)
    previous_name = getattr(_operation_context, "name", None)
    _operation_context.screen = screen
    _operation_context.name = operation_name or getattr(operation, "__name__", "DMM operation")
    try:
        return _execute_dmm_operation_for_self_test(screen, operation)
    finally:
        _operation_context.screen = previous_screen
        _operation_context.name = previous_name
        _operation_context.diagnostic_started = False


def _execute_dmm_operation_for_self_test(screen, operation):
    """Prompt after a transport failure, recover, then retry this operation."""
    silent_attempts = 1
    last_exc = None

    def run_operation():
        if screen.abort_event.is_set():
            raise DMMOperationAborted()
        _operation_context.transaction_session = None
        if not getattr(_operation_context, "diagnostic_started", False):
            _dmm_diagnostic(screen, "before self-test measurement")
            _operation_context.diagnostic_started = True
        result = operation()
        if screen.abort_event.is_set():
            raise DMMOperationAborted()
        return result

    for attempt in range(1, silent_attempts + 1):
        if screen.abort_event.is_set():
            raise DMMOperationAborted()
        with _dmm_io_guard():
            current = _current_dmm_locked()
        if current is None:
            if not (_selftest_probe_existing_handle(screen)
                    or _selftest_discover_rigol_usb(screen, attempt=attempt)):
                print(f"[DMM][SELF-TEST] Silent reconnect attempt {attempt}/"
                      f"{silent_attempts} failed ? no DMM handle.")
                continue
        try:
            return run_operation()
        except DMMOperationAborted:
            raise
        except Exception as exc:
            if not _is_transport_error(exc):
                _dmm_diagnostic(screen, "measurement operation", exc, attempt=attempt)
                raise
            last_exc = exc
            _dmm_diagnostic(screen, "measurement operation", exc, attempt=attempt)
            print(f"[DMM][SELF-TEST] Measurement attempt {attempt}/{silent_attempts} failed: {exc}")

    print(f"[DMM][SELF-TEST] DMM unresponsive after {silent_attempts} silent "
          f"attempts{f' ({last_exc})' if last_exc else ''}.")
    recovery_attempt = 0
    while True:
        if screen.abort_event.is_set() or not _selftest_recover_dmm(screen):
            raise DMMOperationAborted()
        recovery_attempt += 1
        print("[DMM][SELF-TEST] Retrying measurement after operator confirmation...")
        try:
            return run_operation()
        except DMMOperationAborted:
            raise
        except Exception as exc:
            if not _is_transport_error(exc):
                _dmm_diagnostic(screen, "measurement after recovery", exc,
                                attempt=recovery_attempt)
                raise
            _dmm_diagnostic(screen, "measurement after recovery", exc,
                            attempt=recovery_attempt)
            print(f"[DMM][SELF-TEST] Measurement still failing after reconnect: {exc}")

def read_voltage_for_self_test(screen, label="Voltage", min_val=None, max_val=None):
    """Read and validate voltage for Equipment Self Test."""
    try:
        raw = execute_dmm_operation_for_self_test(
            screen,
            lambda: _raw_voltage_query(clear_status=True),
            operation_name=f"{label} voltage",
        )
    except DMMOperationAborted:
        screen.log_signal.emit(f"\u274c DMM unavailable \u2014 {label} not recorded", True)
        return {"value": 0, "observation": "NO DMM", "result": "FAIL"}
    except Exception as exc:
        _report_dmm_read_error(screen, label, exc)
        return {"value": 0, "observation": "READ ERROR", "result": "FAIL"}

    try:
        measured = float(raw)
        if not math.isfinite(measured):
            raise ValueError(f"non-finite voltage measurement: {raw!r}")
        min_v = _to_volts(min_val)
        max_v = _to_volts(max_val)
        display_val = _format_voltage(measured)
        status = ((min_v is None or measured >= min_v)
                  and (max_v is None or measured <= max_v))

        range_txt = ""
        if min_v is not None and max_v is not None:
            range_txt = f"(Range {_format_voltage(min_v)} - {_format_voltage(max_v)})"
        elif min_v is not None:
            range_txt = f"(>{_format_voltage(min_v)})"
        elif max_v is not None:
            range_txt = f"(<{_format_voltage(max_v)})"

        result_text = "PASS" if status else "FAIL"
        result_icon = "\u2705" if status else "\u274c"
        if hasattr(screen, "register_test_result"):
            screen.register_test_result(result_text)
        screen.log_signal.emit(
            f"{label}: {display_val} {range_txt}  {result_text} "
            f"{result_icon}", not status
        )
        return {"value": measured, "observation": display_val, "result": result_text}
    except (TypeError, ValueError, OverflowError) as exc:
        _report_dmm_read_error(screen, label, exc, voltage=True)
        return {"value": 0, "observation": "READ ERROR", "result": "FAIL"}

def execute_dmm_operation(screen, operation):
    """
    Universal wrapper for any DMM hardware operation.

    `operation` is a zero-arg callable that talks to the module-global
    `_dmm` handle and returns a raw value (e.g. a query response string).
    On a genuine transport failure, this function pauses for the existing
    Retry/Abort popup and, on Retry, repeats the SAME operation using the
    current registered DMM session. Non-transport errors (bad
    SCPI, malformed response, parsing problems) are re-raised untouched so
    callers keep their own measurement-validation behavior.
    """
    global _dmm

    previous_screen = getattr(_operation_context, "screen", None)
    previous_name = getattr(_operation_context, "name", None)
    _operation_context.screen = screen
    _operation_context.name = getattr(operation, "__name__", "DMM operation")
    _operation_context.transaction_session = None
    _operation_context.diagnostic_started = False
    try:
        while True:
            if screen.abort_event.is_set():
                raise DMMOperationAborted()
            try:
                if not getattr(_operation_context, "diagnostic_started", False):
                    _dmm_diagnostic(screen, "before measurement")
                    _operation_context.diagnostic_started = True
                return operation()
            except DMMOperationAborted:
                raise
            except Exception as exc:
                if not _is_transport_error(exc):
                    raise
                _dmm_diagnostic(screen, "measurement transport failure", exc)
                if not _recover_dmm(screen, context="measurement"):
                    raise DMMOperationAborted()
                print("[DMM] Retrying interrupted measurement...")
    finally:
        _operation_context.screen = previous_screen
        _operation_context.name = previous_name
        _operation_context.diagnostic_started = False

def force_reset_dmm_state():
    """Report lock state without replacing or force-releasing live locks.

    Retained as a compatibility helper for older callers. Replacing a lock
    while its owner is still unwinding would permit concurrent VISA I/O.
    """
    locks_free = not any(lock.locked() for lock in (
        _dmm_lock, _dmm_reconnect_lock,
    ))
    if locks_free:
        _dmm_ready_event.set()
    print(f"[DMM] Lock state checked; locks_free={locks_free}; no lock reset performed.")
    return locks_free
    
def release_dmm():
    """
    Explicitly close the DMM VISA session after each read sequence.
    This releases the USB interrupt endpoint so the STM32 COM port
    can respond again on a shared USB hub.
    """
    _close_dmm_handle()


def ensure_dmm_connected(screen):
    global _dmm
    # Reuse a session that answers and still identifies as the expected DMM.
    # Discovery is reserved for a missing or demonstrably stale handle.
    with _dmm_lock:
        if _run_all_session_provider is not None:
            try:
                shared_session = _run_all_session_provider()
                if shared_session.connected:
                    _dmm = shared_session.handle
            except Exception:
                pass
        current = _dmm
        try:
            identity = current.query("*IDN?").strip() if current is not None else ""
            current_valid = bool(current is not None and _matches_expected_dmm(identity, None))
        except Exception as exc:
            current_valid = False
            print(f"[DMM] Existing connection validation failed: {type(exc).__name__}: {exc}")
    if current_valid:
        print(f"[DMM] Existing connection validated: {identity}")
        if _run_all_session_provider is not None and _run_all_session_publisher is not None:
            with _dmm_lock:
                session = _run_all_session_provider()
                if not session.connected or session.handle is not current:
                    published = _run_all_session_publisher(
                        current, expected_generation=session.generation,
                        resource_manager=session.resource_manager or _rm,
                        identity=identity,
                    )
                    if published is None:
                        return False
        return True
    if current is not None:
        _close_dmm_handle(expected_handle=current)

    session = (_run_all_session_provider()
               if _run_all_session_provider is not None else None)
    manager = session.resource_manager if session is not None else _rm
    ok, msg, inst, manager = _discover_current_dmm(
        screen, manager,
        expected_identity=session.identity if session is not None else None,
    )
    if ok:
        identity = inst.query("*IDN?").strip()
        with _dmm_lock:
            if _run_all_session_provider is not None and _run_all_session_publisher is not None:
                session = _run_all_session_provider()
                published = _run_all_session_publisher(
                    inst, expected_generation=session.generation,
                    resource_manager=manager, identity=identity,
                )
                if published is None:
                    try:
                        inst.close()
                    except Exception:
                        pass
                    return False
            _dmm = inst
            _rm = manager
        safe_print(f"[DMM] Connected: {msg}")
        return True

    _dmm = None
    return _recover_dmm(screen, context="test start")


def validate_dmm_for_startup(screen=None):
    """Read-only DMM readiness probe for Single/Full Test prechecks.

    When an application registry is available it is authoritative. A failed
    probe leaves the registry, owner reference, and handle untouched; device
    discovery/recovery remains the Connection Screen's responsibility.
    """
    global _dmm
    registry = getattr(screen, "instrument_registry", None) if screen is not None else None
    if registry is not None:
        try:
            session = registry.get("dmm")
        except Exception:
            return False
        handle = session.handle if session.connected else None
        if handle is None:
            return False
        identity = ""
        previous_timeout = None
        timeout_read = False
        with _dmm_lock:
            try:
                previous_timeout = handle.timeout
                timeout_read = True
            except Exception:
                pass
            try:
                if timeout_read:
                    try:
                        if previous_timeout is None or float(previous_timeout) > 2000:
                            handle.timeout = 2000
                    except (TypeError, ValueError, OverflowError):
                        pass
                identity = str(handle.query("*IDN?")).strip()
            except Exception as exc:
                print(f"[DMM] Startup readiness probe failed: {type(exc).__name__}: {exc}")
                return False
            finally:
                if timeout_read:
                    try:
                        handle.timeout = previous_timeout
                    except Exception:
                        pass
            if not _matches_expected_dmm(identity, session.identity):
                print("[DMM] Startup readiness probe failed: registry session identity mismatch")
                return False
            _dmm = handle
            if session.resource_manager is not None:
                globals()["_rm"] = session.resource_manager
        owner = getattr(screen, "psu_owner", None)
        if owner is not None:
            try:
                owner.dmm_connection = handle
            except Exception:
                pass
        print(f"[DMM] Registry session validated for test startup: {identity}")
        return True

    # Compatibility for non-application callers without a registry.
    with _dmm_lock:
        handle = _dmm
        if _run_all_session_provider is not None:
            try:
                session = _run_all_session_provider()
                if session.connected and session.handle is not None:
                    handle = session.handle
            except Exception:
                pass
        if handle is None:
            return False
        try:
            identity = str(handle.query("*IDN?")).strip()
        except Exception as exc:
            print(f"[DMM] Startup readiness probe failed: {type(exc).__name__}: {exc}")
            return False
        if not _matches_expected_dmm(identity, None):
            return False
        _dmm = handle
        return True


def reset_dmm():
    """Call this if you want to force a fresh DMM connection."""
    _close_dmm_handle()


# ===============================
# UNIT STRING → OHMS
# ===============================
def _to_ohms(value):
    """
    Converts:
    1M, 1.2K, 500, 2.2Mohm → ohms
    """

    if value is None:
        return None

    s = str(value).upper().replace("OHM", "").replace("Ω", "").strip()

    multiplier = 1

    if "G" in s:
        multiplier = 1e9
        s = s.replace("G", "")
    elif "M" in s:
        multiplier = 1e6
        s = s.replace("M", "")
    elif "K" in s:
        multiplier = 1e3
        s = s.replace("K", "")

    ohms = float(s) * multiplier
    if not math.isfinite(ohms):
        raise ValueError(f"non-finite resistance limit: {value!r}")
    return ohms


# ===============================
# AUTO FORMAT LIKE REAL DMM
# ===============================
def _format_resistance(value_ohm):
    OVERLOAD_THRESHOLD = 1e10   # anything >= 10 GΩ = overload

    if value_ohm >= OVERLOAD_THRESHOLD:
        return f"> 10 GΩ (OL)"

    if value_ohm >= 1e6:
        return f"{value_ohm/1e6:.2f} MΩ"
    elif value_ohm >= 1e3:
        return f"{value_ohm/1e3:.2f} kΩ"
    else:
        return f"{value_ohm:.2f} Ω"


# ===============================
# LOW-LEVEL HARDWARE I/O (goes through execute_dmm_operation)
# ===============================
def _raw_resistance_query(settle_time=0.25, clear_status=False):
    screen = getattr(_operation_context, "screen", None)
    with _dmm_io_guard():
        dmm = _current_dmm_locked()
        if dmm is None:
            raise RuntimeError("DMM not connected: no authorized handle")
        if clear_status:
            try:
                dmm.write("*CLS")
            except Exception as exc:
                if screen is not None:
                    _dmm_diagnostic(screen, "write *CLS before resistance measurement", exc)
                raise
        try:
            dmm.write(":FUNCtion:RESistance")
        except Exception as exc:
            if screen is not None:
                _dmm_diagnostic(screen, "write :FUNCtion:RESistance", exc)
            raise
        time.sleep(settle_time)
        try:
            return dmm.query(":MEASure:RESistance?").strip()
        except Exception as exc:
            if screen is not None:
                _dmm_diagnostic(screen, "query :MEASure:RESistance?", exc)
            raise


def _raw_voltage_query(settle_time=0.25, clear_status=False):
    screen = getattr(_operation_context, "screen", None)
    with _dmm_io_guard():
        dmm = _current_dmm_locked()
        if dmm is None:
            raise RuntimeError("DMM not connected: no authorized handle")
        if clear_status:
            try:
                dmm.write("*CLS")
            except Exception as exc:
                if screen is not None:
                    _dmm_diagnostic(screen, "write *CLS before voltage measurement", exc)
                raise
        try:
            dmm.write(":FUNCtion:VOLTage:DC")
        except Exception as exc:
            if screen is not None:
                _dmm_diagnostic(screen, "write :FUNCtion:VOLTage:DC", exc)
            raise
        time.sleep(settle_time)
        try:
            return dmm.query(":MEASure:VOLTage:DC?").strip()
        except Exception as exc:
            if screen is not None:
                _dmm_diagnostic(screen, "query :MEASure:VOLTage:DC?", exc)
            raise


# ===============================
# MAIN FUNCTION
# ===============================
def read_resistance(screen, label="Resistance", min_val=None, max_val=None):
    """
    Smart resistance reader with range check + auto unit display

    Examples:
    read_resistance(screen,"R1")
    read_resistance(screen,"R1","1M")
    read_resistance(screen,"R1",None,"500")
    read_resistance(screen,"R1","1K","10K")
    """

    try:
        raw = execute_dmm_operation(screen, _raw_resistance_query)
    except DMMOperationAborted:
        _request_test_abort(screen)
        screen.log_signal.emit(f"❌ DMM unavailable — {label} not recorded", True)
        raise
    except Exception as e:
        _report_dmm_read_error(screen, label, e)
        if hasattr(screen, "register_test_result"):
            screen.register_test_result("FAIL")
        _inspection_checkpoint_after_read(screen)
        return {
            "value": 0,
            "observation": "READ ERROR",
            "result": "FAIL"
        }

    try:
        measured = float(raw)
        if not math.isfinite(measured):
            raise ValueError(f"non-finite resistance measurement: {raw!r}")
        # convert limits
        min_ohm = _to_ohms(min_val)
        max_ohm = _to_ohms(max_val)

        display_val = _format_resistance(measured)

        # ================= ONLY READING =================
        if min_ohm is None and max_ohm is None:
            screen.log_signal.emit(f"{label}: {display_val}", False)
            _inspection_checkpoint_after_read(screen)
            return {
                "value": measured,
                "observation": display_val,
                "result": "OK"
            }

        # ================= RANGE CHECK =================
        status = True

        if min_ohm is not None and measured < min_ohm:
            status = False

        if max_ohm is not None and measured > max_ohm:
            status = False

        # range text
        range_txt = ""
        if min_ohm is not None and max_ohm is not None:
            range_txt = f"(Range {_format_resistance(min_ohm)} - {_format_resistance(max_ohm)})"
        elif min_ohm is not None:
            range_txt = f"(> {_format_resistance(min_ohm)})"
        elif max_ohm is not None:
            range_txt = f"(< {_format_resistance(max_ohm)})"

        # ================= RESULT =================
        result_text = "PASS" if status else "FAIL"
        # 🔴 Update overall flag
        if hasattr(screen, "register_test_result"):
            screen.register_test_result(result_text)

        # emit log
        if status:
            screen.log_signal.emit(
                f"{label}: {display_val} {range_txt}  PASS ✅",
                False
            )
        else:
            screen.log_signal.emit(
                f"{label}: {display_val} {range_txt}  FAIL ❌",
                True
            )

        _inspection_checkpoint_after_read(screen)
        # return structured data
        return {
            "value": measured,
            "observation": display_val,
            "result": result_text
        }

    except Exception as e:
        if "TEST_ABORTED_BY_USER" in str(e):
            raise
        # Parsing / formatting problem — NOT a connectivity issue, so this
        # does not touch the DMM handle or trigger reconnect.
        _report_dmm_read_error(screen, label, e)
        if hasattr(screen, "register_test_result"):
            screen.register_test_result("FAIL")
        _inspection_checkpoint_after_read(screen)
        return {
            "value": 0,
            "observation": "READ ERROR",
            "result": "FAIL"
        }


# ===============================
# UNIT STRING → VOLTS
# ===============================
def _to_volts(value):
    """Convert plain volts or explicit mV/V/kV values to finite volts.

    None remains the sentinel for an omitted optional limit. Unit suffixes
    are case-insensitive; ``M`` is never treated as a mega-volts prefix.
    """
    if value is None:
        return None

    text = str(value).strip()
    match = re.fullmatch(
        r"([+-]?(?:(?:\d+(?:\.\d*)?)|(?:\.\d+))(?:[eE][+-]?\d+)?)"
        r"\s*(mV|kV|V)?",
        text,
        flags=re.IGNORECASE,
    )
    if match is None:
        raise ValueError(f"invalid voltage value: {value!r}")

    magnitude = float(match.group(1))
    unit = (match.group(2) or "V").lower()
    multiplier = {"mv": 1e-3, "v": 1.0, "kv": 1e3}[unit]
    volts = magnitude * multiplier
    if not math.isfinite(volts):
        raise ValueError(f"non-finite voltage value: {value!r}")
    return volts


# ===============================
# AUTO FORMAT VOLTAGE LIKE DMM
# ===============================
def _format_voltage(v):
    if abs(v) >= 1:
        return f"{v:.2f} V"
    else:
        return f"{v*1000:.2f} mV"


# ===============================
# DC VOLTAGE READER
# ===============================
def read_voltage(screen, label="Voltage", min_val=None, max_val=None):
    """
    Smart DC voltage reader

    Examples:
    read_voltage(screen,"V1")
    read_voltage(screen,"V1","5")
    read_voltage(screen,"V1",None,"12V")
    read_voltage(screen,"V1","4.5","5.5")
    read_voltage(screen,"V1","500mV","1V")
    """

    try:
        raw = execute_dmm_operation(screen, _raw_voltage_query)
    except DMMOperationAborted:
        _request_test_abort(screen)
        screen.log_signal.emit(f"❌ DMM unavailable — {label} not recorded", True)
        raise
    except Exception as e:
        _report_dmm_read_error(screen, label, e)
        _inspection_checkpoint_after_read(screen)
        return {
            "value": 0,
            "observation": "READ ERROR",
            "result": "FAIL"
        }

    try:
        measured = float(raw)
        if not math.isfinite(measured):
            raise ValueError(f"non-finite voltage measurement: {raw!r}")

        # convert limits
        min_v = _to_volts(min_val)
        max_v = _to_volts(max_val)

        display_val = _format_voltage(measured)

        # ===== ONLY READING =====
        if min_v is None and max_v is None:
            screen.log_signal.emit(f"{label}: {display_val}", False)
            _inspection_checkpoint_after_read(screen)

            return {
                "value": measured,
                "observation": display_val,
                "result": "PASS"
            }

        status = True

        if min_v is not None and measured < min_v:
            status = False

        if max_v is not None and measured > max_v:
            status = False

        # range text
        range_txt = ""
        if min_v is not None and max_v is not None:
            range_txt = f"(Range {_format_voltage(min_v)} - {_format_voltage(max_v)})"
        elif min_v is not None:
            range_txt = f"(>{_format_voltage(min_v)})"
        elif max_v is not None:
            range_txt = f"(<{_format_voltage(max_v)})"

        # result text
        result_text = "PASS" if status else "FAIL"
        # 🔴 Update overall flag
        if hasattr(screen, "register_test_result"):
            screen.register_test_result(result_text)

        # emit log
        if status:
            screen.log_signal.emit(
                f"{label}: {display_val} {range_txt}  PASS ✅",
                False
            )
        else:
            screen.log_signal.emit(
                f"{label}: {display_val} {range_txt}  FAIL ❌",
                True
            )

        _inspection_checkpoint_after_read(screen)
        # return structured data
        return {
            "value": measured,
            "observation": display_val,
            "result": result_text
        }

    except Exception as e:
        if "TEST_ABORTED_BY_USER" in str(e):
            raise
        # Parsing / formatting problem — NOT a connectivity issue, so this
        # does not touch the DMM handle or trigger reconnect.
        _report_dmm_read_error(screen, label, e)
        _inspection_checkpoint_after_read(screen)
        return {
            "value": 0,
            "observation": "READ ERROR",
            "result": "FAIL"
        }
