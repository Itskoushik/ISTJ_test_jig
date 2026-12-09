from dataclasses import dataclass
from threading import RLock
from typing import Mapping
import re
import time


_recovery_locks_guard = RLock()
_recovery_locks = {}


def get_psu_recovery_lock(owner, fallback_lock=None):
    """Return the shared exclusive-recovery gate for one PSU owner/lock."""
    key = ("owner", id(owner)) if owner is not None else ("lock", id(fallback_lock))
    with _recovery_locks_guard:
        lock = _recovery_locks.get(key)
        if lock is None:
            lock = RLock()
            _recovery_locks[key] = lock
        return lock


@dataclass(frozen=True)
class PSUChannelShutdownResult:
    """Per-channel outcome for an explicit all-channel shutdown sweep."""

    channels: Mapping[int, Mapping[str, object]]

    @property
    def success(self) -> bool:
        return all(
            bool(result.get("success", result.get("verified_off")))
            for result in self.channels.values()
        )

    @property
    def diagnostic(self) -> str:
        failed = []
        for channel, result in self.channels.items():
            if not result.get("verified_off"):
                detail = result.get("error") or f"readback={result.get('readback')!r}"
                failed.append(f"CH{channel}: {detail}")
        return "; ".join(failed)

    def __bool__(self) -> bool:
        return self.success


def run_psu_transaction(owner, fallback_lock, fallback_handle, operation, *, on_session=None,
                        lock_timeout=None):
    """Run a multi-command PSU operation under the authoritative shared lock.

    ``lock_timeout`` is reserved for bounded shutdown transactions. Normal PSU
    operations retain their existing blocking lock semantics.
    """
    if owner is not None:
        lock = getattr(owner, "psu_lock", None)
        if lock is None:
            raise RuntimeError("The ConnectionWorker PSU I/O lock is unavailable")
        if fallback_lock is not None and fallback_lock is not lock:
            raise RuntimeError("Caller PSU lock does not match the authoritative owner lock")
    else:
        lock = fallback_lock
    if lock is None:
        raise RuntimeError("The shared PSU I/O lock is unavailable")
    recovery_lock = get_psu_recovery_lock(owner, lock)

    def _acquire(shared_lock, label):
        if lock_timeout is None:
            shared_lock.acquire()
            return
        if not shared_lock.acquire(timeout=max(0.0, float(lock_timeout))):
            raise TimeoutError(f"Timed out waiting for PSU {label} lock")

    if lock_timeout is None:
        # Keep the established context-manager contract used by the verified
        # test/Disconnect paths and their lock implementations.
        with recovery_lock:
            with lock:
                handle = getattr(owner, "psu_inst", None) if owner is not None else fallback_handle
                if handle is None:
                    raise RuntimeError("The authoritative PSU session is unavailable")
                generation = getattr(owner, "psu_session_generation", None) if owner is not None else None
                if callable(on_session):
                    on_session(handle)
                result = operation(handle)
                if (owner is not None and generation is not None
                        and getattr(owner, "psu_session_generation", generation) != generation):
                    raise RuntimeError("PSU session generation changed during locked transaction")
                return result

    _acquire(recovery_lock, "recovery")
    try:
        _acquire(lock, "I/O")
        try:
            # Resolve the handle only after acquiring the shared I/O lock so
            # replacement cannot retire it during this transaction.
            handle = getattr(owner, "psu_inst", None) if owner is not None else fallback_handle
            if handle is None:
                raise RuntimeError("The authoritative PSU session is unavailable")
            generation = getattr(owner, "psu_session_generation", None) if owner is not None else None
            if callable(on_session):
                on_session(handle)
            result = operation(handle)
            if (owner is not None and generation is not None
                    and getattr(owner, "psu_session_generation", generation) != generation):
                raise RuntimeError("PSU session generation changed during locked transaction")
            return result
        finally:
            lock.release()
    finally:
        recovery_lock.release()


def validate_or_recover_psu_session(owner, fallback_lock, fallback_handle=None, *,
                                    resource_manager=None, diagnostic=print):
    """Validate the shared PSU handle, then safely try a replacement on I/O loss.

    A failed handle is never unpublished or closed here. A candidate must pass
    DP832 identity validation before it replaces the owner's current handle;
    the prior handle is retained on ``owner.previous_psu_inst`` for recovery
    and diagnosis. The owner remains unchanged if targeted recovery fails.
    """
    lock = getattr(owner, "psu_lock", None) if owner is not None else fallback_lock
    if lock is None:
        raise RuntimeError("The shared PSU I/O lock is unavailable")
    if owner is not None and fallback_lock is not None and fallback_lock is not lock:
        raise RuntimeError("Caller PSU lock does not match the authoritative owner lock")

    recovery_lock = get_psu_recovery_lock(owner, lock)
    with recovery_lock:
        with lock:
            handle = getattr(owner, "psu_inst", None) if owner is not None else fallback_handle
            if handle is None:
                raise RuntimeError("The authoritative PSU session is unavailable")
            if callable(resource_manager):
                manager = resource_manager()
            else:
                manager = resource_manager
            if manager is None and owner is not None:
                managers = getattr(owner, "resource_managers", {})
                manager = managers.get("psu") if isinstance(managers, dict) else None

            def query_identity(inst):
                identity = str(inst.query("*IDN?")).strip()
                upper = identity.upper()
                if "RIGOL" not in upper or "DP8" not in upper:
                    raise RuntimeError(f"PSU identity is not a Rigol DP8: {identity!r}")
                return identity

            try:
                identity = query_identity(handle)
                return handle
            except Exception as original_error:
                detail = f"{type(original_error).__name__}: {original_error}"
                markers = ("visaioerror", "vi_error", "visa i/o", "usb", "resource not found",
                           "timeout", "timed out", "device disconnected", "connection lost")
                if not any(marker in detail.lower() for marker in markers):
                    raise
                if manager is None:
                    raise RuntimeError(
                        f"PSU session query failed and no registered VISA manager is available: {detail}"
                    ) from original_error

                resource = (
                    getattr(owner, "psu_connection", None) if owner is not None
                    else getattr(handle, "resource_name", None)
                ) or getattr(handle, "resource_name", None)
                expected_identity = getattr(owner, "psu_identity", None) if owner is not None else None
                diagnostic(
                    f"[PSU STARTUP RECOVERY] Existing handle={id(handle)} "
                    f"resource={resource!r} returned a transport error; "
                    "trying a validated DP832 session while retaining the existing handle."
                )

                candidate = None
                candidate_manager = manager
                try:
                    from psu.psu_helpers import open_fresh_dp832_session
                    candidate, candidate_resource, candidate_identity = open_fresh_dp832_session(
                        candidate_manager, lock, preferred_resource=resource,
                        expected_identity=expected_identity, lock_held=True,
                        targeted_discovery=True,
                    )
                except Exception as first_error:
                    try:
                        from devices import power_supply
                        candidate_manager = power_supply.recover_resource_manager()
                        if candidate_manager is manager:
                            raise first_error
                        candidate, candidate_resource, candidate_identity = open_fresh_dp832_session(
                            candidate_manager, lock, preferred_resource=resource,
                            expected_identity=expected_identity, lock_held=True,
                            targeted_discovery=True,
                        )
                    except Exception as second_error:
                        # The original object is kept published. One final
                        # identity probe catches a transient bus reset that
                        # recovered while VISA was enumerating candidates.
                        try:
                            identity = query_identity(handle)
                            diagnostic(
                                f"[PSU STARTUP RECOVERY] Existing handle={id(handle)} "
                                "responded on the final retry; retaining it."
                            )
                            return handle
                        except Exception as final_error:
                            raise RuntimeError(
                                "PSU startup recovery failed; existing handle was retained. "
                                f"Original query: {detail}; targeted recovery: "
                                f"{type(first_error).__name__}: {first_error}; fresh manager: "
                                f"{type(second_error).__name__}: {second_error}; final retry: "
                                f"{type(final_error).__name__}: {final_error}"
                            ) from second_error

                if owner is not None:
                    owner.previous_psu_inst = handle
                    publish = getattr(owner, "publish_psu_session", None)
                    if callable(publish):
                        publish(
                            candidate,
                            "Startup recovery published identity-validated PSU session",
                            resource_name=candidate_resource,
                            identity=candidate_identity,
                            resource_manager=candidate_manager,
                        )
                    else:
                        owner.psu_inst = candidate
                        owner.psu_connection = candidate_resource
                        owner.psu_identity = candidate_identity
                        managers = getattr(owner, "resource_managers", None)
                        if isinstance(managers, dict):
                            managers["psu"] = candidate_manager
                diagnostic(
                    f"[PSU STARTUP RECOVERY] Validated replacement handle={id(candidate)} "
                    f"resource={candidate_resource!r}; previous handle={id(handle)} retained."
                )
                return candidate


def run_screen_psu_command(screen, command: str, *, retries: int = 3,
                           critical: bool = True) -> str:
    """Execute one SCPI command and synchronously resume it after PSU recovery.

    Screen workers own the existing operator-driven reconnect workflow. This
    helper keeps their current operation blocked until that workflow publishes
    a usable session, then reconciles write-only commands before any replay.
    It never opens a VISA manager or discovers a device itself.
    """
    command = str(command).strip()
    abort_event = getattr(screen, "abort_event", None)

    def check_abort():
        if abort_event is not None and abort_event.is_set():
            from core.test_abort import TestAbortRequested
            raise TestAbortRequested()

    def send():
        check_abort()
        return screen._psu_transaction(
            lambda inst: str(inst.query(command)).strip()
            if "?" in command else (inst.write(command) or "")
        )

    def wait_for_recovery():
        ready = getattr(screen, "_psu_ready_event", None)
        if ready is None:
            raise RuntimeError("PSU recovery completion event is unavailable")
        deadline = time.monotonic() + 300.0
        while not ready.wait(0.1):
            check_abort()
            if time.monotonic() >= deadline:
                raise TimeoutError("PSU recovery did not complete within 300 seconds")
        check_abort()
        if getattr(screen, "_psu_error_handled", False) or getattr(
                screen, "_disconnect_in_progress", False):
            raise RuntimeError("PSU recovery did not publish a usable session")

    ready = getattr(screen, "_psu_ready_event", None)
    if ready is not None and not ready.is_set():
        wait_for_recovery()
    if getattr(screen, "psu_inst", None) is None:
        check_abort()
        if not getattr(screen, "_reconnect_in_progress", False):
            start = getattr(screen, "_start_psu_reconnect_once", None)
            if not callable(start):
                raise RuntimeError("PSU recovery workflow is unavailable")
            start()
        wait_for_recovery()

    def readback(query):
        return str(screen._psu_transaction(lambda inst: inst.query(query))).strip().upper()

    output = re.fullmatch(
        r":?OUTP\s+CH([123])\s*,\s*(ON|OFF)", command, re.IGNORECASE,
    )
    setting = re.fullmatch(
        r"SOUR([123]):(VOLT|CURR)(?::PROT)?\s+([-+]?\d+(?:\.\d*)?(?:[eE][+-]?\d+)?)",
        command, re.IGNORECASE,
    )
    output_channel = int(output.group(1)) if output else None
    output_target = output.group(2).upper() if output else None
    setting_query = None
    setting_target = None
    if setting:
        channel, name, value = setting.groups()
        setting_query = f"SOUR{channel}:{name}"
        if ":PROT" in command.upper():
            setting_query += ":PROT"
        setting_query += "?"
        setting_target = float(value)

    def expected_output_state(raw, target):
        return raw in (("1", "ON") if target == "ON" else ("0", "OFF"))

    soft_errors = (
        "incorrect", "invalid", "undefined header", "syntax error",
        "query interrupted", "query unterminated", "command error",
        "execution error", "otp", "ocp", "ovp",
    )
    transport_markers = (
        "visaioerror", "vi_error", "visa i/o", "resource not found",
        "timeout", "timed out", "usb disconnected", "device disconnected",
        "access denied", "object reference", "not connected", "connection lost",
        "session is unavailable", "session unavailable", "session disconnected",
    )
    idempotent_write = (
        command.upper() == "*CLS"
        or re.fullmatch(r"INST:NSEL\s+[123]", command, re.IGNORECASE)
        or re.fullmatch(r"SYST:(?:REM|LOCK\s+(?:ON|OFF))", command, re.IGNORECASE)
        or re.fullmatch(r"SOUR[123]:(?:VOLT|CURR):PROT:STAT\s+(?:ON|OFF)", command, re.IGNORECASE)
        or re.fullmatch(r"SOUR3:CURR:PROT:CLE", command, re.IGNORECASE)
    )

    def replay_and_verify_after_recovery():
        check_abort()
        if "?" in command:
            return send()
        if output:
            query = f"OUTP? CH{output_channel}"
            actual = readback(query)
            if expected_output_state(actual, output_target):
                return ""
            if actual not in ("0", "OFF", "1", "ON"):
                raise RuntimeError(
                    f"PSU CH{output_channel} state is unknown after recovery; command was not replayed"
                )
            screen._psu_transaction(lambda inst: inst.write(command))
            actual = readback(query)
            if not expected_output_state(actual, output_target):
                raise RuntimeError(
                    f"PSU CH{output_channel} output was not verified {output_target} after recovery"
                )
            return ""
        if setting:
            actual = float(readback(setting_query))
            if abs(actual - setting_target) <= max(1e-6, abs(setting_target) * 1e-6):
                return ""
            screen._psu_transaction(lambda inst: inst.write(command))
            verified = float(readback(setting_query))
            if abs(verified - setting_target) > max(1e-6, abs(setting_target) * 1e-6):
                raise RuntimeError(f"PSU setpoint did not verify after recovery ({setting_query})")
            return ""
        if idempotent_write:
            screen._psu_transaction(lambda inst: inst.write(command))
            return ""
        raise RuntimeError(
            "PSU session recovered, but the interrupted write has no safe readback; "
            "it was not replayed"
        )

    max_attempts = max(1, int(retries))
    recovery_completed = False
    for attempt in range(1, max_attempts + 1):
        try:
            check_abort()
            if recovery_completed:
                return replay_and_verify_after_recovery()
            # Every OFF is first reconciled against current hardware state.
            # Any successful direct write is then verified before returning.
            if output and output_target == "OFF":
                actual = readback(f"OUTP? CH{output_channel}")
                if expected_output_state(actual, "OFF"):
                    return ""
                if actual not in ("0", "OFF", "1", "ON"):
                    raise RuntimeError(f"PSU CH{output_channel} state is unknown; OFF was not sent")
            result = send()
            if output:
                actual = readback(f"OUTP? CH{output_channel}")
                if not expected_output_state(actual, output_target):
                    raise RuntimeError(f"PSU CH{output_channel} output was not verified {output_target}")
            return result
        except Exception as exc:
            check_abort()
            detail = f"{type(exc).__name__}: {exc}"
            lower = detail.lower()
            if any(token in lower for token in soft_errors):
                from core.terminal_logging import safe_print
                safe_print(f"[PSU DIAGNOSTIC] SCPI command rejected: {detail}", flush=True)
                if output and output_target == "OFF":
                    raise
                return ""
            if not any(marker in lower for marker in transport_markers):
                raise
            if not critical:
                raise
            screen._last_psu_transport_error = detail
            from core.terminal_logging import safe_print
            safe_print(
                f"[PSU RECOVERY DIAGNOSTIC] {detail}; command={command!r}; "
                f"attempt={attempt}/{max_attempts}", flush=True,
            )
            start = getattr(screen, "_start_psu_reconnect_once", None)
            if not callable(start):
                raise RuntimeError("PSU recovery workflow is unavailable") from exc
            start()
            wait_for_recovery()
            recovery_completed = True
    raise RuntimeError(f"PSU command failed after recovery: {command}")


def abort_shutdown_ch1_ch2(owner, fallback_lock=None, fallback_handle=None, *,
                            verify_output=True, on_session=None, diagnostic=print,
                            disable_ocp=False):
    """Best-effort independent PSU recovery followed by verified CH1/CH2 OFF.

    Lock order is the PSU recovery gate, then the owner's shared PSU I/O lock.
    A transport failure retires only the failed PSU handle and retries the
    complete idempotent shutdown sequence on a validated DP832 replacement.
    This path has no dependency on a test worker's abort-aware command API.
    """
    lock = getattr(owner, "psu_lock", None) if owner is not None else fallback_lock
    if lock is None:
        raise RuntimeError("The authoritative PSU I/O lock is unavailable")
    if owner is not None and fallback_lock is not None and fallback_lock is not lock:
        raise RuntimeError("Cleanup PSU lock does not match the authoritative owner lock")
    recovery_lock = get_psu_recovery_lock(owner, lock)
    with recovery_lock:
        for attempt in range(2):
            with lock:
                handle = getattr(owner, "psu_inst", None) if owner is not None else fallback_handle
                generation = getattr(owner, "psu_session_generation", None) if owner is not None else None
                resource = (
                    getattr(owner, "psu_connection", None) if owner is not None
                    else getattr(handle, "resource_name", None)
                )
                identity = getattr(owner, "psu_identity", None) if owner is not None else None
                diagnostic(
                    f"[PSU CLEANUP] Resolving authoritative session attempt={attempt + 1} "
                    f"owner={id(owner) if owner is not None else None} generation={generation} "
                    f"resource={resource!r} identity={identity!r} "
                    f"handle={id(handle) if handle is not None else None}"
                )
                if handle is None:
                    failure = RuntimeError("The authoritative PSU session is unavailable")
                    failed_channel = 1
                else:
                    results = {}
                    try:
                        if callable(on_session):
                            on_session(handle)
                        for channel in (1, 2):
                            command = f":OUTP CH{channel},OFF"
                            query = f":OUTP? CH{channel}"
                            diagnostic(f"[PSU CLEANUP] write {command}")
                            handle.write(command)
                            raw = None
                            if verify_output:
                                raw = handle.query(query)
                            state = str(raw).strip().upper() if verify_output else None
                            verified = bool(verify_output and state in ("0", "OFF"))
                            successful = verified if verify_output else True
                            results[channel] = {
                                "write_succeeded": True, "readback": raw,
                                "verified_off": verified,
                                "verification_required": bool(verify_output),
                                "success": successful,
                                "error": None if successful else f"{query}={raw!r}",
                            }
                            diagnostic(
                                f"[PSU CLEANUP] CH{channel} OFF "
                                f"{'verified' if verified else 'command sent' if successful else 'NOT verified'}"
                                + (f" ({query}={raw!r})" if verify_output else " (readback policy: command only)")
                            )
                            if disable_ocp and successful:
                                command = f"SOUR{channel}:CURR:PROT:STAT OFF"
                                diagnostic(f"[PSU CLEANUP] write {command}")
                                handle.write(command)
                                diagnostic(f"[PSU CLEANUP] CH{channel} OCP disabled")
                            # A valid query showing ON is an output-state
                            # failure, not evidence that replacing VISA will help.
                            # Continue to CH2 so both approved OFF requests run.
                        if (owner is not None and generation is not None
                                and getattr(owner, "psu_session_generation", generation) != generation):
                            raise RuntimeError("PSU session generation changed during abort shutdown")
                        diagnostic("[PSU CLEANUP] Required CH1/CH2 shutdown operations completed")
                        return PSUChannelShutdownResult(results)
                    except Exception as exc:
                        failure = exc
                        failed_channel = next((ch for ch in (1, 2) if ch not in results), 1)
                        results[failed_channel] = {
                            "write_succeeded": False, "readback": None,
                            "verified_off": False, "success": False,
                            "verification_required": bool(verify_output),
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                        diagnostic(
                            f"[PSU CLEANUP] CH{failed_channel} OFF failed | "
                            f"{type(exc).__name__}: {exc}"
                        )
                if attempt == 1 or owner is None:
                    if owner is None and handle is not None:
                        manager = None
                        resource_missing = True
                    else:
                        raise failure
                else:
                    managers = getattr(owner, "resource_managers", {})
                    manager = managers.get("psu") if isinstance(managers, dict) else None
                    resource_missing = manager is None or not resource

                if owner is None or resource_missing:
                    # Without a saved resource/manager, do not retire or close
                    # the currently owned handle. Still make the ordered CH2
                    # OFF attempt on that handle after CH1 failure, and keep
                    # CH1 failed so cleanup cannot claim success.
                    for channel in range(failed_channel + 1, 3):
                        command = f":OUTP CH{channel},OFF"
                        query = f":OUTP? CH{channel}"
                        try:
                            diagnostic(f"[PSU CLEANUP] write {command} on existing session")
                            handle.write(command)
                            raw = handle.query(query) if verify_output else None
                            verified = bool(verify_output and str(raw).strip().upper() in ("0", "OFF"))
                            success = verified if verify_output else True
                            results[channel] = {
                                "write_succeeded": True, "readback": raw,
                                "verified_off": verified,
                                "verification_required": bool(verify_output),
                                "success": success,
                                "error": None if success else f"{query}={raw!r}",
                            }
                        except Exception as follow_error:
                            results[channel] = {
                                "write_succeeded": False, "readback": None,
                                "verified_off": False, "verification_required": bool(verify_output),
                                "success": False,
                                "error": f"{type(follow_error).__name__}: {follow_error}",
                            }
                    if resource_missing and owner is not None:
                        diagnostic(
                            "[PSU RECOVERY] no targeted replacement context; "
                            "retaining the current handle and reporting failed channel"
                        )
                    return PSUChannelShutdownResult(results)

                # Invalidate and close only the failed PSU instrument. Never
                # close its ResourceManager here; the manager may be borrowed.
                old = handle
                old_id = id(old) if old is not None else None
                diagnostic(f"[PSU RECOVERY] Retiring stale PSU session handle={old_id}")
                publish = getattr(owner, "publish_psu_session", None)
                if callable(publish):
                    publish(None, "abort cleanup retiring failed PSU session")
                else:
                    owner.psu_inst = None
                if old is not None:
                    try:
                        old.close()
                    except Exception as close_error:
                        diagnostic(f"[PSU RECOVERY] stale handle close failed: {close_error}")

                from psu.psu_helpers import open_fresh_dp832_session
                try:
                    candidate, new_resource, new_identity = open_fresh_dp832_session(
                        manager, lock, preferred_resource=resource,
                        expected_identity=identity, lock_held=True,
                    )
                except Exception as first_error:
                    # Replace only the PSU module's unusable manager. The old
                    # manager is deliberately not closed while handles may be borrowed.
                    try:
                        from devices import power_supply
                        manager = power_supply.recover_resource_manager()
                        candidate, new_resource, new_identity = open_fresh_dp832_session(
                            manager, lock, preferred_resource=resource,
                            expected_identity=identity, lock_held=True,
                        )
                    except Exception as second_error:
                        diagnostic(
                            f"[PSU RECOVERY] targeted replacement failed: "
                            f"{type(first_error).__name__}: {first_error}; "
                            f"{type(second_error).__name__}: {second_error}"
                        )
                        raise RuntimeError(
                            f"Targeted PSU recovery failed: {second_error}"
                        ) from second_error

                if callable(publish):
                    publish(
                        candidate, "abort cleanup published replacement PSU session",
                        resource_name=new_resource, identity=new_identity,
                        resource_manager=manager,
                    )
                else:
                    owner.psu_inst = candidate
                    owner.psu_connection = new_resource
                    owner.psu_identity = new_identity
                    if isinstance(managers, dict):
                        managers["psu"] = manager
                diagnostic(
                    f"[PSU RECOVERY] Replacement validated and published "
                    f"generation={getattr(owner, 'psu_session_generation', None)} "
                    f"resource={new_resource!r} old_handle={old_id} new_handle={id(candidate)}"
                )


def disable_all_psu_channel_ocp(owner, fallback_lock=None, fallback_handle=None, *,
                                on_session=None, diagnostic=print):
    """Disable and verify over-current protection on CH1, CH2 and CH3."""
    def disable_and_verify(inst):
        failures = []
        for channel in (1, 2, 3):
            command = f"SOUR{channel}:CURR:PROT:STAT OFF"
            query = f"SOUR{channel}:CURR:PROT:STAT?"
            try:
                diagnostic(f"[PSU OCP CLEANUP] write {command}")
                inst.write(command)
                state = str(inst.query(query)).strip().upper()
                if state not in ("0", "OFF"):
                    raise RuntimeError(f"{query} returned {state!r}")
                diagnostic(f"[PSU OCP CLEANUP] CH{channel} protection disabled and verified")
            except Exception as exc:
                failures.append(f"CH{channel}: {type(exc).__name__}: {exc}")
                diagnostic(f"[PSU OCP CLEANUP] CH{channel} protection disable failed: {exc}")
        if failures:
            raise RuntimeError("; ".join(failures))

    return run_psu_transaction(
        owner, fallback_lock, fallback_handle, disable_and_verify,
        on_session=on_session,
    )
