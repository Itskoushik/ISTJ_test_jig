"""
PSUAutomation
=============

Lightweight PSU control used exclusively by SelfTestWorker
(equipment_self_check_screen.py). No voltage monitoring — self-tests
drive the PSU directly via raw SCPI and don't need live readings.
"""

import time
import threading
from dataclasses import dataclass, field
from itertools import count
from threading import Event, Lock, RLock
from enum import Enum
from contextlib import contextmanager

import pyvisa

from core.stm32_commands import STM32RelayController
from psu.psu_commands import PSUCommands
from psu.psu_helpers import find_psu, find_psu_specific


class PSUAutomationHost:
    """
    Callback interface PSUAutomation needs from whatever owns it.
    """

    def log(self, message: str, is_error: bool = False):
        raise NotImplementedError

    def is_aborted(self) -> bool:
        raise NotImplementedError

    def notify_disconnect_toast(self):
        pass  # optional — default no-op

    def request_operator_ack(self, title: str, message: str):
        raise NotImplementedError

    def on_reconnect_failed(self):
        raise NotImplementedError

    def pause_device_listeners(self):
        pass  # optional — default no-op

    def restore_device_listener(self, listener):
        pass  # optional — default no-op

    def on_psu_session_replaced(self, handle, resource_manager, owner):
        pass

    def on_psu_session_disconnected(self, error):
        pass

    def validate_psu_session(self):
        """Optional authoritative-owner check; None means no shared owner."""
        return None

    def recover_psu_session(self, stale_handle, error):
        """Optional shared-owner recovery hook; None means unsupported."""
        return None


class PSULifecycleState(str, Enum):
    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    READY = "READY"
    OPERATING = "OPERATING"
    RECOVERING = "RECOVERING"
    SHUTTING_DOWN = "SHUTTING_DOWN"
    FAILED = "FAILED"


@dataclass
class PSUOperationContext:
    """Lifecycle record for one SCPI operation, retained across recovery."""
    operation_id: int
    name: str
    command: str
    parameters: str = ""
    channel: int | None = None
    state: str = "PENDING"
    transmission_started: bool = False
    transport_call_returned: bool = False
    acknowledgement_received: bool = False
    physical_state_verified: bool = False
    complete: bool = False
    recovery_attempt_id: int = 0
    history: list = field(default_factory=lambda: ["PENDING"])

    def transition(self, state):
        self.state = state
        self.history.append(state)


class PSUAutomation:
    """
    Owns the PSU VISA connection and channel workers.
    No voltage monitoring — self-tests don't need live readings.
    """

    def __init__(self, host: PSUAutomationHost):
        self.host = host

        self.psu_lock = RLock()
        # Lazy — a ResourceManager is only opened if find_psu() is actually
        # called (i.e. no existing PSU handle could be borrowed from
        # DeviceMonitor). The normal/happy path borrows the live handle and
        # never touches VISA discovery at all, so eagerly opening one here
        # on every SelfTestWorker instantiation just leaked a VISA session
        # per self-test click for no reason.
        self.rm = None
        self.psu_inst = None
        self.lifecycle_state = PSULifecycleState.DISCONNECTED
        self._resource_manager_owner = None
        self._owns_resource_manager = False

        self.current_channel = None

        # VISA resource string of the PSU, cached so a forced-OFF recovery
        # can reopen THIS device directly (no bus-wide scan).
        self._psu_resource_name = None

        # Reconnect state
        self._psu_ready_event = Event()
        self._psu_ready_event.set()
        self._psu_error_handled = False
        self._disconnect_in_progress = False
        self._reconnect_in_progress = False
        self._reconnect_lock = Lock()
        # Serializes a multi-command channel setup without holding the shared
        # VISA I/O lock across a recovery prompt.
        self._configuration_lock = Lock()
        self._operation_ids = count(1)
        self._recovery_ids = count(1)
        self.active_operation = None
        self.last_operation = None

    def _record_session_lifecycle(self, name, handle=None, **details):
        """Emit non-blocking PSU ownership diagnostics without probing VISA."""
        try:
            from core.crash_diagnostics import event as crash_event
            worker = getattr(self.host, "worker", None)
            monitor = getattr(worker, "_monitor", None)
            registry = (getattr(worker, "instrument_registry", None)
                        or getattr(monitor, "registry", None))
            session = registry.get("psu") if registry is not None else None
            crash_event(
                name, screen=worker, registry=registry, owner=self,
                resource_key="psu", handle_id=(hex(id(handle))
                                               if handle is not None else None),
                resource_manager_id=(hex(id(self.rm)) if self.rm is not None else None),
                resource_generation=(session.generation if session is not None else None),
                operation=self.active_operation, lifecycle_state=self.lifecycle_state.value,
                **details,
            )
        except Exception:
            # Diagnostics must never alter the hardware recovery path.
            pass

    @staticmethod
    def _requires_state_verification(command):
        return PSUAutomation._output_command_state(command) is not None

    @contextmanager
    def _io_guard(self):
        while not self.psu_lock.acquire(timeout=0.1):
            if self.host.is_aborted():
                from core.test_abort import TestAbortRequested
                raise TestAbortRequested()
        try:
            if self.host.is_aborted():
                from core.test_abort import TestAbortRequested
                raise TestAbortRequested()
            yield
        finally:
            self.psu_lock.release()

    def bind_session(self, handle, resource_manager=None, *, owner=None, io_lock=None):
        """Borrow the authoritative Device Monitor PSU session."""
        if handle is None:
            if resource_manager is not None:
                self.rm = resource_manager
                self._resource_manager_owner = owner
                self._owns_resource_manager = False
            if io_lock is not None:
                self.psu_lock = io_lock
            self.lifecycle_state = PSULifecycleState.DISCONNECTED
            return False
        self.psu_inst = handle
        if resource_manager is not None:
            self.rm = resource_manager
        self._resource_manager_owner = owner
        self._owns_resource_manager = False
        self._psu_resource_name = getattr(handle, "resource_name", None)
        if io_lock is not None:
            self.psu_lock = io_lock
        self.lifecycle_state = PSULifecycleState.READY
        return True

    def _publish_session(self):
        callback = getattr(self.host, "on_psu_session_replaced", None)
        if callback is not None and self.psu_inst is not None:
            owner = callback(
                self.psu_inst, self.rm,
                self._resource_manager_owner or "PSUAutomation",
            )
            if owner:
                self._resource_manager_owner = owner
                self._owns_resource_manager = False

    def release_owned_session(self, *, manager_safe_to_close=False):
        """Release a private PSU handle; close its manager only when explicitly safe."""
        if not self._owns_resource_manager or self._resource_manager_owner != "PSUAutomation":
            return False
        inst, manager = self.psu_inst, self.rm
        self.lifecycle_state = PSULifecycleState.SHUTTING_DOWN
        close_error = None
        manager_closed = manager is None
        try:
            if inst is not None:
                try:
                    self._record_session_lifecycle(
                        "PSU_HANDLE_CLOSE_STARTED", inst, operation_name="release_owned_session",
                    )
                    inst.close()
                    self._record_session_lifecycle(
                        "PSU_HANDLE_CLOSED", inst, operation_name="release_owned_session",
                    )
                except Exception as exc:
                    close_error = exc
            if manager is not None and manager_safe_to_close:
                try:
                    self._record_session_lifecycle(
                        "PSU_RESOURCE_MANAGER_CLOSE_STARTED", inst,
                        operation_name="release_owned_session",
                    )
                    manager.close()
                    manager_closed = True
                    self._record_session_lifecycle(
                        "PSU_RESOURCE_MANAGER_CLOSED", inst,
                        operation_name="release_owned_session",
                    )
                except Exception as exc:
                    close_error = close_error or exc
        finally:
            self.psu_inst = None
            if manager_closed:
                self.rm = None
                self._owns_resource_manager = False
                self._resource_manager_owner = None
            self._psu_resource_name = None
            self.lifecycle_state = PSULifecycleState.DISCONNECTED
        if close_error is not None:
            raise close_error
        return True

    # ------------------------------------------------------------------
    # Low level SCPI
    # ------------------------------------------------------------------

    def psu_send_command(self, command: str, _retries: int = 3,
                         _recovery_attempted: bool = False) -> str:
        command_text = str(command).strip()
        pieces = command_text.split(None, 1)
        operation = PSUOperationContext(
            operation_id=next(self._operation_ids),
            name=pieces[0] if pieces else "empty",
            command=command_text,
            parameters=pieces[1] if len(pieces) > 1 else "",
            channel=self._command_channel(command),
        )
        previous = self.active_operation
        self.active_operation = operation
        if previous is None:
            self.last_operation = operation
        try:
            result = self._execute_psu_command(
                command, _retries, _recovery_attempted, operation,
            )
            if (self._requires_state_verification(command)
                    and not operation.physical_state_verified):
                operation.complete = False
                operation.transition("REQUIRES_STATE_VERIFICATION")
            elif not operation.complete:
                if "?" in command:
                    operation.acknowledgement_received = True
                operation.complete = True
                operation.transition("COMPLETED")
            return result
        except Exception:
            if operation.state not in ("CANCELLED", "FAILED"):
                operation.transition("CANCELLED" if self.host.is_aborted() else "FAILED")
            raise
        finally:
            self.active_operation = previous
            if previous is None:
                self.last_operation = operation

    @staticmethod
    def _command_channel(command):
        import re
        match = re.search(r"(?:CH|SOUR)([123])", str(command), re.IGNORECASE)
        return int(match.group(1)) if match else None

    def _execute_psu_command(self, command, _retries, _recovery_attempted, operation):
        from core.test_abort import TestAbortRequested
        if not self._psu_ready_event.is_set():
            while not self._psu_ready_event.wait(timeout=0.1):
                if self.host.is_aborted():
                    raise TestAbortRequested()
            if self.host.is_aborted():
                from core.test_abort import TestAbortRequested
                raise TestAbortRequested()
        if self._psu_error_handled:
            raise RuntimeError(f"PSU recovery is active; command was not sent: {command}")
        if self._disconnect_in_progress:
            raise RuntimeError(f"PSU disconnect is active; command was not sent: {command}")
        if self.host.is_aborted():
            from core.test_abort import TestAbortRequested
            raise TestAbortRequested()

        # A non-null VISA object can already have been retired by DeviceMonitor
        # after a confirmed USB removal. Rebind a current registry session (or
        # enter its targeted recovery path) before issuing any PSU command.
        validate_session = getattr(self.host, "validate_psu_session", None)
        if callable(validate_session):
            authoritative = validate_session()
            if authoritative is False:
                stale_handle = self.psu_inst
                self._psu_error_handled = True
                self.lifecycle_state = PSULifecycleState.RECOVERING
                try:
                    recovered = bool(self.host.recover_psu_session(
                        stale_handle,
                        RuntimeError("Authoritative PSU session is disconnected"),
                    ))
                except TestAbortRequested:
                    raise
                except Exception as recovery_error:
                    recovered = False
                    print(
                        f"[PSU RECOVERY] Pre-operation recovery raised "
                        f"{type(recovery_error).__name__}: {recovery_error}", flush=True,
                    )
                if not recovered or self.psu_inst is None:
                    self.lifecycle_state = PSULifecycleState.FAILED
                    self._disconnect_in_progress = True
                    self.host.on_reconnect_failed()
                    raise RuntimeError(
                        f"PSU session is disconnected; command was not sent: {command}"
                    )
                self._psu_error_handled = False
                self._disconnect_in_progress = False
                self.lifecycle_state = PSULifecycleState.READY

        if not self.psu_inst:
            raise RuntimeError(f"PSU is not connected; command was not sent: {command}")

        for attempt in range(1, _retries + 1):
            try:
                self.lifecycle_state = PSULifecycleState.OPERATING
                operation.transition("EXECUTING")
                with self._io_guard():
                    operation.transmission_started = True
                    operation.transition("AWAITING_ACKNOWLEDGEMENT")
                    if "?" in command:
                        result = self.psu_inst.query(command).strip()
                        operation.acknowledgement_received = True
                    else:
                        self.psu_inst.write(command)
                        result = ""
                    operation.transport_call_returned = True
                self.lifecycle_state = PSULifecycleState.READY
                return result
            except Exception as exc:
                if isinstance(exc, TestAbortRequested):
                    raise
                self.lifecycle_state = PSULifecycleState.READY
                exc_str = str(exc).lower()
                print(f"[PSU] I/O error (attempt {attempt}/{_retries}): {exc}")

                if self._is_transport_error(exc):
                    operation.transition("INTERRUPTED")
                    stale_handle = self.psu_inst
                    self._psu_error_handled = True
                    self.lifecycle_state = PSULifecycleState.RECOVERING
                    operation.recovery_attempt_id = next(self._recovery_ids)
                    self._technical_recovery_log(
                        operation, exc, attempt,
                    )
                    operation.transition("RECOVERING")
                    try:
                        recovered = bool(self.host.recover_psu_session(stale_handle, exc))
                    except TestAbortRequested:
                        raise
                    except Exception as recovery_error:
                        recovered = False
                        print(
                            f"[PSU RECOVERY] Shared recovery raised "
                            f"{type(recovery_error).__name__}: {recovery_error}", flush=True,
                        )
                    if not recovered or self.psu_inst is None:
                        self.lifecycle_state = PSULifecycleState.FAILED
                        self._disconnect_in_progress = True
                        self.host.on_reconnect_failed()
                        raise RuntimeError(
                            f"PSU disconnected; shared recovery failed for command {command!r}"
                        ) from exc
                    self._psu_error_handled = False
                    self._disconnect_in_progress = False
                    self.lifecycle_state = PSULifecycleState.READY
                    operation.transition("READY_TO_RESUME")
                    from core.terminal_logging import safe_print
                    safe_print(
                        f"[PSU DIAGNOSTIC] operation_id={operation.operation_id} "
                        f"recovery_attempt_id={operation.recovery_attempt_id} "
                        "result=SESSION_VALIDATED_AND_PUBLISHED; resuming_same_command",
                        flush=True,
                    )
                    if "?" in command:
                        # A query is read-only, so repeat the exact query once
                        # after validation through the same session owner.
                        value = self._execute_psu_command(
                            command, 1, True, operation,
                        )
                        return value
                    output = self._output_command_state(command)
                    if output is not None:
                        channel, requested_state = output
                        actual = self._query_output_state(channel)
                        safe_print(
                            f"[PSU DIAGNOSTIC] operation_id={operation.operation_id} "
                            f"recovery_attempt_id={operation.recovery_attempt_id} "
                            f"state_readback=CH{channel}:{actual}; requested={requested_state}",
                            flush=True,
                        )
                        if actual == requested_state:
                            operation.physical_state_verified = True
                            print(
                                f"[PSU RECOVERY] Ambiguous output command resolved by readback "
                                f"CH{channel}={actual}; command not replayed", flush=True,
                            )
                            return ""
                        if actual not in ("ON", "OFF"):
                            self.host.on_reconnect_failed()
                            raise RuntimeError(
                                f"PSU CH{channel} state is unknown after reconnect; "
                                f"ambiguous command {command!r} was not replayed"
                            ) from exc
                        # Only replay after a fresh readback proves the
                        # requested state was not reached.
                        self.psu_send_command(
                            command, _retries=1, _recovery_attempted=True,
                        )
                        actual = self._query_output_state(channel)
                        if actual != requested_state:
                            self.host.on_reconnect_failed()
                            raise RuntimeError(
                                f"PSU CH{channel} output did not verify {requested_state} "
                                f"after recovery (reported {actual!r})"
                            ) from exc
                        operation.physical_state_verified = True
                        return ""
                    # *CLS is idempotent and precedes any channel-setting
                    # command in configure_channel. Repeating it after a
                    # validated replacement session is safe and preserves the
                    # exact interrupted operation boundary.
                    if command.strip().upper() == "*CLS":
                        return self.psu_send_command(command, _retries=1)
                    setting = self._configuration_setting(command)
                    if setting is not None:
                        query, target = setting
                        try:
                            actual = float(self.psu_send_command(query, _retries=1))
                        except Exception as readback_error:
                            self.host.on_reconnect_failed()
                            raise RuntimeError(
                                f"PSU setpoint outcome is unknown after reconnect; "
                                f"{command!r} was not replayed ({readback_error})"
                            ) from exc
                        if abs(actual - target) <= max(1e-6, abs(target) * 1e-6):
                            operation.physical_state_verified = True
                            safe_print(
                                f"[PSU DIAGNOSTIC] operation_id={operation.operation_id} "
                                f"setpoint_readback={query}:{actual}; requested={target}; "
                                "decision=do_not_replay",
                                flush=True,
                            )
                            print(
                                f"[PSU RECOVERY] Ambiguous setpoint resolved by readback "
                                f"{query}={actual}; command not replayed", flush=True,
                            )
                            return ""
                        self.psu_send_command(command, _retries=1)
                        verified = float(self.psu_send_command(query, _retries=1))
                        if abs(verified - target) > max(1e-6, abs(target) * 1e-6):
                            self.host.on_reconnect_failed()
                            raise RuntimeError(
                                f"PSU setpoint {query} did not verify {target} "
                                f"after recovery (reported {verified})"
                            ) from exc
                        operation.physical_state_verified = True
                        return ""
                    # Configuration or other writes may have reached the PSU.
                    # Do not repeat them without an operation-specific readback.
                    self.host.on_reconnect_failed()
                    raise RuntimeError(
                        f"PSU session recovered, but command outcome is ambiguous; "
                        f"{command!r} was not replayed"
                    ) from exc

                # A dead VISA session also contains the word "invalid"
                # ("session or object reference is invalid") — that is a
                # transport failure, not a bad SCPI command.
                _dead_session = any(t in exc_str for t in (
                    "vi_error_inv_object", "vi_error_conn_lost",
                    "session or object reference is invalid",
                ))
                _soft_errors = (
                    "incorrect", "invalid", "undefined header",
                    "syntax error", "query interrupted", "query unterminated",
                    "command error", "execution error", "otp", "ocp", "ovp",
                )
                if not _dead_session and any(token in exc_str for token in _soft_errors):
                    print(f"[PSU] Soft SCPI error — skipping reconnect: {exc}")
                    raise RuntimeError(f"PSU rejected command {command!r}: {exc}") from exc

                if attempt < _retries:
                    time.sleep(0.3)
                    continue

                _hard_errors = (
                    "visaioerror", "resource not found", "timeout",
                    "not connected", "unable to connect", "no listeners",
                    "vi_error", "access denied", "object reference",
                )
                if not any(token in exc_str for token in _hard_errors):
                    print(f"[PSU] Non-transport error after retries — skipping reconnect: {exc}")
                    raise RuntimeError(f"PSU command {command!r} failed: {exc}") from exc

                if self._reconnect_in_progress:
                    raise RuntimeError(
                        f"PSU reconnect is already active; command was not sent: {command}"
                    ) from exc
                self._psu_error_handled = True
                self.lifecycle_state = PSULifecycleState.RECOVERING
                threading.Thread(
                    target=self._background_reconnect,
                    daemon=True,
                    name="PSU-reconnect"
                ).start()
                raise RuntimeError(
                    f"PSU transport failed for command {command!r}; reconnect started"
                ) from exc
        return ""

    def _technical_recovery_log(self, operation, error, attempt):
        generation = "unknown"
        monitor = getattr(getattr(self.host, "worker", None), "_monitor", None)
        try:
            session = monitor.registry.get("psu") if monitor is not None else None
            if session is not None:
                generation = getattr(session, "generation", "unknown")
        except Exception:
            pass
        from core.terminal_logging import safe_print
        safe_print(
            f"[PSU DIAGNOSTIC] operation_id={operation.operation_id} "
            f"name={operation.name} channel={operation.channel} command={operation.command!r} "
            f"state={operation.state} transmission_started={operation.transmission_started} "
            f"acknowledgement_received={operation.acknowledgement_received} "
            f"session_generation={generation} recovery_attempt_id={operation.recovery_attempt_id} "
            f"transport_error={type(error).__name__}: {error}",
            flush=True,
        )

    @staticmethod
    def _is_transport_error(exc):
        message = f"{type(exc).__name__}: {exc}".lower()
        return any(marker in message for marker in (
            "vi_error_io", "vi_error_conn_lost", "vi_error_inv_object",
            "vi_error_resource_not_found", "visaioerror", "visa i/o error",
            "usb disconnected", "device disconnected", "resource not found",
            "session or object reference is invalid", "connection lost",
            "timed out", "timeout", "access denied",
            "not connected", "unable to connect", "no listeners",
        ))

    @staticmethod
    def _output_command_state(command):
        import re
        match = re.fullmatch(r"\s*:OUTP\s+CH([123])\s*,\s*(ON|OFF)\s*", str(command), re.IGNORECASE)
        return (int(match.group(1)), match.group(2).upper()) if match else None

    @staticmethod
    def _configuration_setting(command):
        import re
        match = re.fullmatch(
            r"\s*SOUR([12]):(VOLT|CURR)\s+([-+]?\d+(?:\.\d*)?(?:[eE][-+]?\d+)?)\s*",
            str(command), re.IGNORECASE,
        )
        if not match:
            return None
        channel, setting, value = match.groups()
        return f"SOUR{channel}:{setting}?", float(value)

    def _query_output_state(self, channel):
        if self.host.is_aborted():
            from core.test_abort import TestAbortRequested
            raise TestAbortRequested()
        if self.psu_inst is None:
            return "UNKNOWN"
        state = str(self.psu_send_command(
            f":OUTP? CH{channel}", _retries=1,
        )).strip().upper()
        if state in ("1", "ON"):
            return "ON"
        if state in ("0", "OFF"):
            return "OFF"
        return "UNKNOWN"

    def _safe_set_remote(self):
        try:
            with self.psu_lock:
                if self.psu_inst:
                    self.psu_inst.write("SYST:REM")
        except Exception as e:
            print(f"[PSU] SYST:REM suppressed (already remote or benign): {e}")

    def freeze_psu_front_panel(self):
        self.psu_send_command(PSUCommands.SYSTEM_LOCK_ON)
        self.host.log("PSU front panel LOCKED (SYST:LOCK ON)", False)

    def unfreeze_psu_front_panel(self):
        self.psu_send_command(PSUCommands.SYSTEM_LOCK_OFF)
        self.host.log("PSU front panel UNLOCKED (SYST:LOCK OFF)", False)

    def find_psu(self):
        if self.psu_inst is not None and self.lifecycle_state == PSULifecycleState.READY:
            return self.psu_inst
        self.lifecycle_state = PSULifecycleState.CONNECTING
        if self.rm is None:
            self.rm = pyvisa.ResourceManager()
            self._owns_resource_manager = True
            self._resource_manager_owner = "PSUAutomation"
        inst = find_psu(self)
        if inst is None:
            self.lifecycle_state = PSULifecycleState.FAILED
            return None
        self.psu_inst = inst
        self._psu_resource_name = getattr(inst, "resource_name", None)
        self.lifecycle_state = PSULifecycleState.READY
        self._publish_session()
        return inst

    def configure_channel(self, channel: int, voltage: float, current: float):
        """Configure and enable one channel atomically, then verify it is ON."""
        if channel not in (1, 2, 3):
            raise ValueError(f"Invalid PSU channel: {channel}")
        if not self.psu_inst:
            raise RuntimeError("PSU is not connected")
        ocp_limit = round(float(current) + 0.2, 3)
        with self._configuration_lock:
            self.psu_send_command("*CLS")
            time.sleep(0.1)
            self.psu_send_command(f"SOUR{channel}:VOLT {voltage}")
            if channel == 1 and float(voltage) == 28.0:
                print("[PSU CONFIG] Power Supply set to 28V, CH1", flush=True)
            time.sleep(0.05)
            self.psu_send_command(f"SOUR{channel}:CURR {current}")
            time.sleep(0.05)
            self.psu_send_command(f"SOUR{channel}:CURR:PROT {ocp_limit}")
            self.psu_send_command(f"SOUR{channel}:CURR:PROT:STAT ON")
            if self.host.is_aborted():
                from core.test_abort import TestAbortRequested
                raise TestAbortRequested()
            self.psu_send_command(f":OUTP CH{channel},ON")
            output_operation = self.last_operation
            state = self.psu_send_command(f":OUTP? CH{channel}").strip().upper()
        if state not in ("1", "ON"):
            self.lifecycle_state = PSULifecycleState.FAILED
            raise RuntimeError(
                f"PSU CH{channel} output did not verify ON (reported {state!r})"
            )
        if output_operation is not None and state in ("1", "ON"):
            output_operation.physical_state_verified = True
            output_operation.complete = True
            output_operation.transition("COMPLETED")
        if channel == 1 and float(voltage) == 28.0:
            print("[PSU OUTPUT] CH1 OUTPUT ON", flush=True)
        self.current_channel = channel
        self.lifecycle_state = PSULifecycleState.READY
        return True

    def set_channel_output(self, channel: int, enabled: bool) -> bool:
        """Set one channel's output and return success only after readback."""
        if channel not in (1, 2, 3):
            raise ValueError(f"Invalid PSU channel: {channel}")
        expected = ("1", "ON") if enabled else ("0", "OFF")
        command = "ON" if enabled else "OFF"
        with self._configuration_lock:
            self.psu_send_command(f":OUTP CH{channel},{command}")
            output_operation = self.last_operation
            state = self.psu_send_command(f":OUTP? CH{channel}").strip().upper()
        ok = state in expected
        if ok and output_operation is not None:
            output_operation.physical_state_verified = True
            output_operation.complete = True
            output_operation.transition("COMPLETED")
        self.lifecycle_state = PSULifecycleState.READY if ok else PSULifecycleState.FAILED
        return ok

    # ------------------------------------------------------------------
    # Channel workers — no voltage monitoring
    # ------------------------------------------------------------------

    def worker_channel_1(self):
        """CH1: 28V / 2.6A, output ON."""
        self.configure_channel(1, 28.0, 2.6)
        time.sleep(0.5)
        self.current_channel = 1
        time.sleep(2)

    def worker_ch2_28v(self):
        self.configure_channel(2, 28.0, 2.0)
        time.sleep(0.5)
        self.current_channel = 2
        self.host.log("Ch2 OUTPUT ON (28V, 2.0A)", False)

    def worker_ch3_5v(self):
        self.configure_channel(3, 5.0, 1.0)
        time.sleep(0.5)
        self.current_channel = 3
        self.host.log("Ch3 OUTPUT ON (5V, 1.0A)", False)

    def worker_ch2_12v(self):
        self.configure_channel(2, 12.0, 2.0)
        time.sleep(0.5)
        self.current_channel = 2
        self.host.log("Ch2 OUTPUT ON (12V, 2.0A)", False)

    def worker_ch2_5v(self):
        self.configure_channel(2, 5.0, 2.0)
        time.sleep(0.5)
        self.current_channel = 2
        self.host.log("Ch2 OUTPUT ON (5V, 2.0A)", False)

    def turn_off_psu_output(self, channel: int) -> bool:
        try:
            verified = self.force_channel_off(channel)
            if not verified:
                self.host.log(f"ERROR: PSU CH{channel} OFF could not be verified", True)
                return False
            self.host.log(f"Ch{channel} output turned OFF (verified)", False)
            return verified
        except Exception as e:
            self.host.log(f"ERROR: Failed to turn off output - {str(e)}", True)
            return False

    # ------------------------------------------------------------------
    # Verified forced-OFF — PSU-only recovery, terminal diagnostics only
    # ------------------------------------------------------------------

    _FORCE_OFF_MAX_ATTEMPTS = 2     # attempt 1 + one recapture-and-retry

    def _raw_off_and_verify(self, channel: int, operation=None) -> bool:
        """
        OFF + channel-specific output read-back on the raw handle, under psu_lock. Bypasses
        psu_send_command() on purpose: that method swallows every I/O
        error and returns "", which is how a failed OFF used to look like
        success. Raises on I/O error; returns False if OUTP? still reads ON.
        """
        with self._io_guard():
            # Resolve the handle only after acquiring the same lock used by
            # recovery. A replacement can never leave this transaction using
            # a previously captured, retired instrument reference.
            inst = self.psu_inst
            if inst is None:
                return False
            self.lifecycle_state = PSULifecycleState.SHUTTING_DOWN
            # Read the live state while holding the shared I/O lock. This is
            # deliberately not cached: the answer is valid only for this
            # session and this serialized transaction. If already OFF, avoid
            # sending a second OFF write; if the query fails, recovery handles
            # the uncertain state as before.
            if operation is not None:
                operation.transition("EXECUTING")
            state = inst.query(f":OUTP? CH{channel}").strip().upper()
            if operation is not None:
                operation.acknowledgement_received = True
            if state in ("0", "OFF"):
                if operation is not None:
                    operation.physical_state_verified = True
                    operation.complete = True
                    operation.transition("COMPLETED")
                self.lifecycle_state = PSULifecycleState.READY
                return True
            time.sleep(0.05)
            if operation is not None:
                operation.transmission_started = True
                operation.transition("AWAITING_ACKNOWLEDGEMENT")
            inst.write(f":OUTP CH{channel},OFF")
            if operation is not None:
                operation.transport_call_returned = True
            time.sleep(0.1)
            state = inst.query(f":OUTP? CH{channel}").strip().upper()
            if operation is not None:
                operation.acknowledgement_received = True
        verified = state in ("0", "OFF")
        if operation is not None:
            operation.physical_state_verified = verified
            operation.complete = verified
            operation.transition("COMPLETED" if verified else "FAILED")
        self.lifecycle_state = (
            PSULifecycleState.READY if verified else PSULifecycleState.FAILED
        )
        return verified

    def _recapture_psu_for_off(self) -> bool:
        """
        Get a fresh PSU instrument instance. Touches ONLY the PSU: closes
        the old PSU handle, reopens the cached PSU resource directly, and
        fails closed if no saved address exists. Never scans VISA resources,
        calls rm.close(), or opens/closes the
        DMM, scope, APX or STM32 sessions.
        """
        try:
            shared_recovery = getattr(self.host, "recover_psu_session", None)
            if callable(shared_recovery):
                old = self.psu_inst
                self.lifecycle_state = PSULifecycleState.RECOVERING
                if old is not None and self._psu_resource_name is None:
                    self._psu_resource_name = getattr(old, "resource_name", None)
                self._psu_error_handled = True
                shared_result = shared_recovery(
                    old, RuntimeError("PSU forced-OFF transport recovery")
                )
                if shared_result:
                    self._psu_error_handled = False
                    self._disconnect_in_progress = False
                    self.lifecycle_state = PSULifecycleState.READY
                    print("[PSU FORCE-OFF] Shared DeviceMonitor PSU session recovered", flush=True)
                    return True
                if shared_result is False:
                    print("[PSU FORCE-OFF] Shared DeviceMonitor PSU recovery failed", flush=True)
                    self.lifecycle_state = PSULifecycleState.FAILED
                    return False
            old = self.psu_inst
            self.lifecycle_state = PSULifecycleState.RECOVERING
            if self._psu_resource_name is None and old is not None:
                self._psu_resource_name = getattr(old, "resource_name", None)

            if not self._psu_resource_name:
                print("[PSU FORCE-OFF] Recovery cannot proceed: no saved PSU resource address")
                return False

            if self.rm is None:
                self.lifecycle_state = PSULifecycleState.CONNECTING
                self.rm = pyvisa.ResourceManager()
                self._owns_resource_manager = True
                self._resource_manager_owner = "PSUAutomation"

            try:
                with self.psu_lock:
                    if old is not None and self.psu_inst is old:
                        self._record_session_lifecycle(
                            "PSU_HANDLE_CLOSE_STARTED", old,
                            operation_name="forced_off_recapture",
                        )
                        old.close()      # PSU session only
                        self._record_session_lifecycle(
                            "PSU_HANDLE_CLOSED", old,
                            operation_name="forced_off_recapture",
                        )
                    if self.psu_inst is old:
                        self.psu_inst = None
            except Exception:
                pass
            if old is not None:
                self.host.on_psu_session_disconnected("PSU OFF recovery in progress")

            new_inst = None
            new_inst = find_psu_specific(self._psu_resource_name, self)
            if new_inst is None:
                print("[PSU FORCE-OFF] Recapture failed — PSU not found")
                return False

            self._psu_resource_name = getattr(new_inst, "resource_name", self._psu_resource_name)
            self.psu_inst = new_inst
            self.lifecycle_state = PSULifecycleState.READY
            self._safe_set_remote()
            self._publish_session()
            print(f"[PSU FORCE-OFF] Fresh PSU instance captured ({self._psu_resource_name})")
            return True
        except Exception as exc:
            print(f"[PSU FORCE-OFF] Recapture raised: {exc}")
            return False

    def force_channel_off(self, channel: int, max_attempts: int = _FORCE_OFF_MAX_ATTEMPTS) -> bool:
        """
        Turn `channel` OFF and verify. On failure: recapture the PSU handle
        and retry. Bounded to `max_attempts`. Returns True only if OUTP?
        confirmed OFF. Diagnostics go to the terminal only.
        """
        inst = self.psu_inst
        operation = PSUOperationContext(
            operation_id=next(self._operation_ids), name="OUTP", parameters=f"CH{channel},OFF",
            command=f":OUTP CH{channel},OFF", channel=channel,
        )
        previous = self.active_operation
        self.active_operation = operation
        if previous is None:
            self.last_operation = operation
        if self._psu_resource_name is None and inst is not None:
            self._psu_resource_name = getattr(inst, "resource_name", None)

        for attempt in range(1, max_attempts + 1):
            try:
                if self.host.is_aborted():
                    from core.test_abort import TestAbortRequested
                    raise TestAbortRequested()
                # Only wait if a reconnect is actually running; after a
                # FAILED reconnect the ready-event stays cleared forever.
                if self._reconnect_in_progress:
                    while not self._psu_ready_event.wait(timeout=0.1):
                        if self.host.is_aborted():
                            from core.test_abort import TestAbortRequested
                            raise TestAbortRequested()

                if self._raw_off_and_verify(channel, operation):
                    print(f"[PSU FORCE-OFF] CH{channel} OFF verified (attempt {attempt}/{max_attempts})")
                    self.active_operation = previous
                    if previous is None:
                        self.last_operation = operation
                    return True
                print(f"[PSU FORCE-OFF] CH{channel} still ON after OFF (attempt {attempt}/{max_attempts})")
            except Exception as exc:
                from core.test_abort import TestAbortRequested
                if isinstance(exc, TestAbortRequested):
                    self.lifecycle_state = (
                        PSULifecycleState.READY if self.psu_inst is not None
                        else PSULifecycleState.DISCONNECTED
                    )
                    operation.transition("CANCELLED")
                    self.active_operation = previous
                    if previous is None:
                        self.last_operation = operation
                    raise
                self.lifecycle_state = PSULifecycleState.FAILED
                if self._is_transport_error(exc):
                    operation.transition("INTERRUPTED")
                print(f"[PSU FORCE-OFF] CH{channel} OFF raised (attempt {attempt}/{max_attempts}): {exc}")

            if attempt < max_attempts:
                print(f"[PSU FORCE-OFF] Recapturing PSU handle before retrying CH{channel}...")
                operation.recovery_attempt_id = next(self._recovery_ids)
                operation.transition("RECOVERING")
                if not self._recapture_psu_for_off():
                    break   # nothing to retry on
                operation.transition("READY_TO_RESUME")
        self.lifecycle_state = PSULifecycleState.FAILED
        operation.complete = False
        if operation.state != "FAILED":
            operation.transition("FAILED")
        self.active_operation = previous
        if previous is None:
            self.last_operation = operation
        return False

    def ensure_channel_off(self, channel: int) -> bool:
        """
        Blocking guard: returns only after CH{channel} is verified OFF, or
        the operator has manually turned it OFF and clicked OK. Automatic
        attempts are bounded; the popup is shown once (OK button only);
        after OK there is ONE best-effort re-check, then the flow resumes.
        Returns True only after output readback confirms OFF.
        """
        if self.force_channel_off(channel):
            return True

        print(f"[PSU FORCE-OFF] CH{channel} automatic recovery failed — requesting manual OFF")
        try:
            self.host.request_operator_ack(
                "⚠ Manual Action Required",
                f"PSU Channel {channel} could not be turned OFF automatically.\n\n"
                f"Please manually turn OFF PSU Channel {channel} on the PSU front panel.\n\n"
                "Click OK once the channel is OFF.",
            )
        except Exception as exc:
            print(f"[PSU FORCE-OFF] Manual-OFF popup failed: {exc}")
            return False

        verified = self.force_channel_off(channel, max_attempts=1)
        print(f"[PSU FORCE-OFF] CH{channel} after operator OK — "
              f"{'verified OFF' if verified else 'OFF could not be verified'}")
        return verified

    # ------------------------------------------------------------------
    # Disconnect / reconnect recovery
    # ------------------------------------------------------------------

    def _background_reconnect(self, max_attempts: int = 5, delay: float = 3.0):
        lock = self._reconnect_lock
        acquired = lock.acquire(blocking=False)
        if not acquired:
            print("[PSU RECONNECT] Already in progress — skipping")
            return
        self._reconnect_in_progress = True
        self.lifecycle_state = PSULifecycleState.RECOVERING
        self._psu_ready_event.clear()
        try:
            self.host.pause_device_listeners()

            saved_resource = self._psu_resource_name or getattr(
                self.psu_inst, "resource_name", None
            )

            try:
                with self.psu_lock:
                    old_handle = self.psu_inst
                    if old_handle is not None:
                        self._record_session_lifecycle(
                            "PSU_HANDLE_CLOSE_STARTED", old_handle,
                            operation_name="background_reconnect",
                        )
                        old_handle.close()
                        self._record_session_lifecycle(
                            "PSU_HANDLE_CLOSED", old_handle,
                            operation_name="background_reconnect",
                        )
                    if self.psu_inst is old_handle:
                        self.psu_inst = None
            except Exception:
                pass
            self.host.on_psu_session_disconnected("PSU transport recovery in progress")

            saved_channel = self.current_channel or 1
            self.host.notify_disconnect_toast()

            print("[PSU RECONNECT] Waiting for operator to reconnect the PSU cable...")
            self.host.request_operator_ack(
                "⚠ PSU Disconnected",
                "The PSU connection has been lost.\n\n"
                "Please ensure:\n"
                "  • PSU USB cable is firmly connected\n"
                "  • PSU power switch is ON\n"
                "  • All power cables are seated properly\n\n"
                "Click OK when PSU is connected and ready — "
                "the system will then attempt to reconnect automatically.",
            )
            print("[PSU RECONNECT] Operator confirmed PSU ready; starting targeted reconnect")

            for attempt in range(1, max_attempts + 1):
                if self.host.is_aborted():
                    return
                if not saved_resource:
                    print("[PSU RECONNECT] No saved PSU resource address; refusing VISA scan")
                    break
                print(f"[PSU RECONNECT] Attempt {attempt}/{max_attempts}...")
                time.sleep(delay)
                try:
                    if self.rm is None:
                        self.rm = pyvisa.ResourceManager()
                        self._owns_resource_manager = True
                        self._resource_manager_owner = "PSUAutomation"
                    new_inst = find_psu_specific(saved_resource, self)
                    if not new_inst:
                        continue
                    self.psu_inst = new_inst
                    self._psu_resource_name = getattr(new_inst, "resource_name", saved_resource)
                    self.lifecycle_state = PSULifecycleState.READY
                    self._publish_session()
                    self._safe_set_remote()
                    time.sleep(0.2)

                    # Restore ISTJ board power under the shared lock and
                    # verify it before resuming test operations.
                    with self.psu_lock:
                        self.psu_inst.write("INST:NSEL 3")
                        time.sleep(0.05)
                        self.psu_inst.write(":SOUR3:VOLT 5.0")
                        self.psu_inst.write(":SOUR3:CURR 1.0")
                        self.psu_inst.write(":SOUR3:CURR:PROT 1.2")
                        self.psu_inst.write(":SOUR3:CURR:PROT:STAT ON")
                        self.psu_inst.write(":OUTP CH3,ON")
                        time.sleep(0.1)
                        state = self.psu_inst.query(":OUTP? CH3").strip().upper()
                        if state not in ("1", "ON"):
                            raise RuntimeError(
                                f"PSU CH3 recovery output did not verify ON: {state!r}"
                            )
                        self.psu_inst.write(f"INST:NSEL {saved_channel}")
                        time.sleep(0.1)

                    try:
                        sync_ok = STM32RelayController.send_with_retry(STM32RelayController.sync)
                        if sync_ok:
                            print("[PSU RECONNECT] STM32 sync confirmed after PSU restore")
                        else:
                            self.host.log("⚠ STM32 sync failed after PSU restore — relays may be unreliable", True)
                    except Exception as sync_err:
                        self.host.log(f"⚠ STM32 sync error: {sync_err}", True)

                    self._psu_error_handled = False

                    self.host.request_operator_ack(
                        "✅ PSU Reconnected Successfully",
                        "PSU has been reconnected.\n\n"
                        "The self-test will resume from where it paused.\n\n"
                        "Click OK to continue.",
                    )

                    self._psu_ready_event.set()
                    print("[PSU RECONNECT] PSU reconnected; self-test resuming")
                    return

                except Exception as exc:
                    print(f"[PSU RECONNECT] Attempt {attempt} failed: {exc}")
                    failed_handle = self.psu_inst
                    try:
                        with self.psu_lock:
                            if failed_handle is not None and self.psu_inst is failed_handle:
                                self._record_session_lifecycle(
                                    "PSU_HANDLE_CLOSE_STARTED", failed_handle,
                                    operation_name="failed_reconnect_candidate",
                                    attempt=attempt,
                                )
                                failed_handle.close()
                                self._record_session_lifecycle(
                                    "PSU_HANDLE_CLOSED", failed_handle,
                                    operation_name="failed_reconnect_candidate",
                                    attempt=attempt,
                                )
                            if self.psu_inst is failed_handle:
                                self.psu_inst = None
                    except Exception:
                        pass
                    if failed_handle is not None:
                        self.host.on_psu_session_disconnected(
                            f"PSU recovery attempt failed: {exc}"
                        )

            print("[PSU RECONNECT] ✗ All attempts failed — aborting")
            self.lifecycle_state = PSULifecycleState.FAILED
            self.host.log("❌ PSU reconnect failed — self-test aborted.", True)
            self._disconnect_in_progress = True
            self.host.on_psu_session_disconnected("PSU reconnect failed")
            self.host.on_reconnect_failed()

        finally:
            if self.psu_inst is None and self.lifecycle_state == PSULifecycleState.RECOVERING:
                self.lifecycle_state = PSULifecycleState.FAILED
            self._psu_ready_event.set()
            self._reconnect_in_progress = False
            lock.release()

    def check_abort(self):
        if self.host.is_aborted():
            raise Exception("TEST_ABORTED_BY_USER")
        if not self._psu_ready_event.is_set():
            self.host.log("⏸ Paused — waiting for PSU to reconnect...", False)
            self._psu_ready_event.wait(timeout=300)
            if self.host.is_aborted():
                raise Exception("TEST_ABORTED_BY_USER")
            self.host.log("▶ PSU ready — resuming.", False)
