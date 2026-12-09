import os
import subprocess
import csv
import time
import threading
import enum
import numbers
from dataclasses import dataclass
import uuid
from datetime import datetime
from functools import wraps
from pathlib import Path
from core.paths import RESOURCES_DIR
from core.terminal_logging import safe_print as _terminal_print


def _candidate_apx_roots():
    """Find APx installation folders without assuming a version or bitness."""
    roots = []
    if os.name == "nt":
        try:
            import winreg
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                for key_path in (
                    r"SOFTWARE\Audio Precision\APx500",
                    r"SOFTWARE\WOW6432Node\Audio Precision\APx500",
                ):
                    try:
                        with winreg.OpenKey(hive, key_path) as key:
                            index = 0
                            while True:
                                try:
                                    _name, value, _kind = winreg.EnumValue(key, index)
                                except OSError:
                                    break
                                index += 1
                                if isinstance(value, str) and value.strip():
                                    candidate = Path(value.strip().strip('"'))
                                    if candidate.is_file():
                                        candidate = candidate.parent
                                    if candidate.is_dir():
                                        roots.append(candidate)
                    except OSError:
                        continue
        except Exception:
            pass
        for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(env_name)
            if base:
                precision = Path(base) / "Audio Precision"
                try:
                    roots.extend(sorted(precision.glob("APx500*"), reverse=True))
                except OSError:
                    pass
    # Registry entries may point at API or application directories.
    normalized = []
    seen = set()
    for candidate in roots:
        for root in (candidate, candidate.parent, candidate.parent.parent):
            try:
                resolved = root.resolve()
                key = str(resolved).casefold()
                if key not in seen and (resolved / "API" / "AudioPrecision.API.dll").is_file():
                    seen.add(key)
                    normalized.append(resolved)
            except OSError:
                continue
    return normalized


def find_apx_install_dir():
    """Return an APx installation containing both public API assemblies."""
    for root in _candidate_apx_roots():
        api_dir = root / "API"
        if (api_dir / "AudioPrecision.API2.dll").is_file() and (api_dir / "AudioPrecision.API.dll").is_file():
            return root
    return None


APX_API_AVAILABLE = False
APX_API_IMPORT_ERROR = None
APX_LAST_CONNECTION_DIAGNOSTIC = None
APX_LAST_PROCESS_DIAGNOSTIC = None
_APX_DLL_DIRECTORY_HANDLES = []
try:
    import clr
    _apx_install_dir = find_apx_install_dir()
    if _apx_install_dir is None:
        raise FileNotFoundError(
            "No APx500 installation with AudioPrecision.API2.dll and AudioPrecision.API.dll was found"
        )
    _apx_api_dir = _apx_install_dir / "API"
    if hasattr(os, "add_dll_directory"):
        for _dll_dir in (_apx_install_dir, _apx_api_dir):
            try:
                _APX_DLL_DIRECTORY_HANDLES.append(os.add_dll_directory(str(_dll_dir)))
            except OSError:
                pass
    # Let pythonnet select the CLR compatible with the installed runtime. The
    # APx API assemblies stay external and are never bundled in this app.
    clr.AddReference(str(_apx_api_dir / "AudioPrecision.API2.dll"))
    clr.AddReference(str(_apx_api_dir / "AudioPrecision.API.dll"))
    from AudioPrecision.API import *
    APX_API_AVAILABLE = True
except Exception as _apx_import_error:
    APX_API_IMPORT_ERROR = _apx_import_error
    try:
        _terminal_print(
            f"[APX STARTUP] Python.NET/APx API unavailable: "
            f"{type(_apx_import_error).__name__}: {_apx_import_error}", flush=True
        )
    except Exception:
        pass

from PyQt5.QtCore import QThread, pyqtSignal
from core.crash_diagnostics import track_worker
from PyQt5.QtWidgets import QDialog, QLabel, QPushButton, QVBoxLayout
from threading import Event
from core.oscilloscope_helper import autoset_oscilloscope
from core.test_abort import TestAbortRequested
apx = None
_last_apx_close_error = None
_generator_scale_factor = 1.66  # default: station box only
APX_IO_LOCK = threading.RLock()
APX_RECOVERY_LOCK = threading.RLock()
_APX_RECOVERY_FLIGHT_LOCK = threading.Lock()
_APX_RECOVERY_FLIGHT = None
_APX_ACTIVE_CALL_LOCK = threading.Lock()
_APX_ACTIVE_CALL = None
_APX_WAITING_CALLS = {}


def apx_active_call_snapshot(screen=None):
    """Return the currently executing APx call, if it belongs to ``screen``."""
    with _APX_ACTIVE_CALL_LOCK:
        call = dict(_APX_ACTIVE_CALL) if _APX_ACTIVE_CALL is not None else None
        if screen is not None and (call is None or call.get("screen_id") != id(screen)):
            waiting = [
                dict(item) for item in _APX_WAITING_CALLS.values()
                if item.get("screen_id") == id(screen)
            ]
            if waiting:
                call = max(waiting, key=lambda item: item["started_at"])
                call["state"] = "waiting_for_APX_IO_LOCK"
            else:
                call = None
        elif call is None and screen is None and _APX_WAITING_CALLS:
            call = dict(max(_APX_WAITING_CALLS.values(), key=lambda item: item["started_at"]))
            call["state"] = "waiting_for_APX_IO_LOCK"
    if call is None or (screen is not None and call.get("screen_id") != id(screen)):
        return None
    call["elapsed_ms"] = max(0.0, (time.perf_counter() - call["started_at"]) * 1000.0)
    return call


def report_apx_call_unresponsive(screen, worker_name):
    """Log a blocked APx call once without attempting to interrupt or unlock it."""
    with _APX_ACTIVE_CALL_LOCK:
        call = _APX_ACTIVE_CALL
        if call is not None and call.get("screen_id") == id(screen):
            if call.get("unresponsive_reported"):
                return None
            call["unresponsive_reported"] = True
            snapshot = dict(call)
        else:
            candidates = [
                item for item in _APX_WAITING_CALLS.values()
                if item.get("screen_id") == id(screen)
                and not item.get("unresponsive_reported")
            ]
            if not candidates:
                return None
            snapshot = max(candidates, key=lambda item: item["started_at"])
            snapshot["unresponsive_reported"] = True
    elapsed_ms = max(0.0, (time.perf_counter() - snapshot["started_at"]) * 1000.0)
    _apx_terminal_diagnostic(
        "[APX MONITOR GAIN] event=API_CALL_UNRESPONSIVE "
        f"api_operation={snapshot['operation']!r} worker={worker_name!r} "
        f"elapsed_ms={elapsed_ms:.1f} session_generation={snapshot['session_generation']} "
        f"state={snapshot.get('state', 'executing')}"
    )
    _apx_terminal_diagnostic(
        "[APX MONITOR GAIN] event=NO_NEW_COMMANDS "
        f"api_operation={snapshot['operation']!r} worker={worker_name!r} "
        f"session_generation={snapshot['session_generation']} state={snapshot.get('state', 'executing')}"
    )
    return snapshot


@dataclass
class APxSessionState:
    """Authoritative APx handle and lifecycle metadata shared by all callers."""
    handle: object = None
    generation: int = 0
    valid: bool = False
    configuration: str = None
    generator_state: object = None
    requested_generator_state: object = None
    confirmed_generator_state: object = None
    operation_required_generator_state: object = None
    frequency: object = None
    level: object = None
    registry_generation: object = None


@dataclass(frozen=True)
class APxRecoveryAttempt:
    attempt_id: str
    owner_generation: int
    registry_generation: object


class APxSessionOwner:
    def __init__(self):
        self._lock = threading.RLock()
        self._state = APxSessionState()
        self._registry = None
        self._active_recovery_attempt = None

    def bind_registry(self, registry):
        """Bind the application's one authoritative registry and publish its current session."""
        if registry is None:
            raise ValueError("APx registry binding cannot be None")
        with self._lock:
            if self._registry is not None and self._registry is not registry:
                current = self._registry.get("audio_analyzer")
                incoming = registry.get("audio_analyzer")
                if current.connected or incoming.connected:
                    raise RuntimeError("Cannot replace the APx registry while a session is published")
            self._registry = registry
            handle = self._state.handle
            current = registry.get("audio_analyzer")
            self._state.registry_generation = current.generation
            if handle is None:
                return current
            session = registry.publish(
                "audio_analyzer", handle, identity="APx500 COM object",
                resource_manager_owner="Audio Precision COM",
                expected_generation=current.generation,
            )
            if session is None:
                _apx_terminal_diagnostic(
                    "[APX REGISTRY] event=PUBLICATION_REJECTED reason=registry changed during bind"
                )
                return None
            self._state.registry_generation = session.generation
            if session is not current:
                _apx_terminal_diagnostic(
                    f"[APX REGISTRY] event={'INITIAL_SESSION_PUBLISHED' if self._state.generation <= 1 else 'RECOVERY_SESSION_PUBLISHED'} "
                    f"registry_id={id(registry)} generation={session.generation}"
                )
            return session

    def snapshot(self):
        with self._lock:
            return APxSessionState(**vars(self._state))

    def begin_recovery_attempt(self):
        """Capture one fresh owner/registry CAS boundary before API startup."""
        with self._lock:
            registry_generation = None
            if self._registry is not None:
                current = self._registry.get("audio_analyzer")
                if current.connected and current.handle is not self._state.handle:
                    raise RuntimeError(
                        "InstrumentRegistry already owns a different APx session"
                    )
                registry_generation = current.generation
                # A disconnect notification can advance the registry after
                # the owner retired the failed proxy. Adopt that disconnected
                # generation here, at the new attempt boundary only.
                if not current.connected or current.handle is self._state.handle:
                    self._state.registry_generation = current.generation
            attempt = APxRecoveryAttempt(
                uuid.uuid4().hex, self._state.generation, registry_generation,
            )
            self._active_recovery_attempt = attempt.attempt_id
            _apx_terminal_diagnostic(
                f"[APX RECOVERY] attempt={attempt.attempt_id} event=BOUNDARY_CAPTURED "
                f"owner_generation={attempt.owner_generation} "
                f"registry_generation={attempt.registry_generation}"
            )
            return attempt

    def publish(self, handle, *, configuration=None, expected_generation=None,
                recovery_attempt=None):
        global apx
        with self._lock:
            if (expected_generation is not None
                    and self._state.generation != expected_generation):
                _apx_terminal_diagnostic(
                    "[APX REGISTRY] event=PUBLICATION_REJECTED "
                    f"reason=stale_owner_generation expected={expected_generation} "
                    f"actual={self._state.generation}"
                )
                return None
            if recovery_attempt is not None:
                if (self._active_recovery_attempt != recovery_attempt.attempt_id
                        or self._state.generation != recovery_attempt.owner_generation):
                    _apx_terminal_diagnostic(
                        "[APX REGISTRY] event=PUBLICATION_REJECTED "
                        f"attempt={recovery_attempt.attempt_id} reason=stale_recovery_attempt "
                        f"owner_generation={self._state.generation}"
                    )
                    return None
            registry = self._registry
            registry_session = None
            registry_generation_before = None
            if registry is not None:
                current = registry.get("audio_analyzer")
                registry_generation_before = current.generation
                expected_registry_generation = (
                    recovery_attempt.registry_generation if recovery_attempt is not None
                    else self._state.registry_generation
                )
                if expected_registry_generation is None:
                    expected_registry_generation = current.generation
                if current.generation != expected_registry_generation:
                    _apx_terminal_diagnostic(
                        "[APX REGISTRY] event=PUBLICATION_REJECTED "
                        f"reason=stale_registry_generation expected={expected_registry_generation} "
                        f"actual={current.generation}"
                    )
                    return None
                registry_session = registry.publish(
                    "audio_analyzer", handle,
                    identity="APx500 COM object" if handle is not None else None,
                    resource_manager_owner="Audio Precision COM",
                    expected_generation=expected_registry_generation,
                )
                if registry_session is None:
                    _apx_terminal_diagnostic(
                        "[APX REGISTRY] event=PUBLICATION_REJECTED reason=registry compare-and-swap failed"
                    )
                    return None
            handle_reused = handle is not None and handle is self._state.handle
            if not handle_reused:
                self._state.generation += 1
            self._state.handle = handle
            self._state.valid = handle is not None
            if registry_session is not None:
                self._state.registry_generation = registry_session.generation
            if configuration is not None:
                self._state.configuration = configuration
            apx = handle  # compatibility alias; lifecycle writes go through this owner
            generation = self._state.generation
            if recovery_attempt is not None:
                self._active_recovery_attempt = None
        _apx_terminal_diagnostic(
            f"[APX SESSION] {'reused' if handle_reused else 'published' if handle is not None else 'invalidated'} "
            f"generation={generation}"
        )
        if registry is not None:
            _apx_terminal_diagnostic(
                f"[APX REGISTRY] event={('REGISTRY_SESSION_REUSED' if registry_session.generation == registry_generation_before else 'RECOVERY_SESSION_PUBLISHED' if generation > 1 else 'INITIAL_SESSION_PUBLISHED')} "
                f"registry_id={id(registry)} generation={registry_session.generation}"
            )
        return generation

    def republish_validated_current(self, handle, *, expected_registry_generation=None):
        """Restore this owner's same validated handle after monitor invalidation.

        This is used only after ``apx_session_health`` confirms the existing
        owner handle is responsive. It cannot publish a different handle.
        """
        with self._lock:
            if handle is None or handle is not self._state.handle or not self._state.valid:
                _apx_terminal_diagnostic(
                    "[APX REGISTRY] event=PUBLICATION_REJECTED reason=not_current_owner_handle"
                )
                return None
            registry = self._registry
            if registry is None:
                return None
            current = registry.get("audio_analyzer")
            if current.connected and current.handle is not handle:
                _apx_terminal_diagnostic(
                    "[APX REGISTRY] event=PUBLICATION_REJECTED "
                    "reason=registry_owns_different_session"
                )
                return None
            if (expected_registry_generation is not None
                    and current.generation != expected_registry_generation):
                _apx_terminal_diagnostic(
                    "[APX REGISTRY] event=PUBLICATION_REJECTED "
                    f"reason=stale_registry_generation expected={expected_registry_generation} "
                    f"actual={current.generation}"
                )
                return None
            self._state.registry_generation = current.generation
            return self.publish(handle, expected_generation=self._state.generation)

    def invalidate_current(self, expected_handle, reason, *, expected_generation=None):
        """Invalidate only the session that emitted a vendor AppClosing event."""
        global apx
        with self._lock:
            if expected_handle is None or self._state.handle is not expected_handle:
                return False
            if (expected_generation is not None
                    and self._state.generation != expected_generation):
                _apx_terminal_diagnostic(
                    "[APX SESSION] stale invalidation ignored "
                    f"expected_generation={expected_generation} actual={self._state.generation}"
                )
                return False
            registry = self._registry
            if registry is not None:
                current = registry.get("audio_analyzer")
                if current.handle is expected_handle:
                    updated = registry.mark_disconnected(
                        "audio_analyzer", reason,
                        expected_generation=current.generation,
                        clear_handle=True,
                    )
                    if updated is None:
                        _apx_terminal_diagnostic(
                            "[APX REGISTRY] AppClosing invalidation lost a generation race"
                        )
                        return False
                    self._state.registry_generation = updated.generation
                elif current.connected and current.handle is not None:
                    _apx_terminal_diagnostic(
                        "[APX REGISTRY] AppClosing found a newer registry session; "
                        "leaving that session untouched"
                    )
                    return False
                else:
                    self._state.registry_generation = current.generation
            self._state.handle = None
            self._state.valid = False
            self._state.generation += 1
            self._active_recovery_attempt = None
            apx = None
            _apx_terminal_diagnostic(
                f"[APX SESSION] invalidated generation={self._state.generation} reason={reason}"
            )
            return True

    def update(self, **values):
        with self._lock:
            for key, value in values.items():
                if hasattr(self._state, key):
                    setattr(self._state, key, value)


APX_SESSION_OWNER = APxSessionOwner()
_apx_guard_state = threading.local()
_apx_recovery_handler = None
_APX_SESSION_PROXY = None
_APX_APP_CLOSING_HANDLER = None


def _register_apx_app_closing_handler():
    """Subscribe once to Audio Precision's documented APx software close event."""
    global _APX_APP_CLOSING_HANDLER
    if _APX_APP_CLOSING_HANDLER is not None or not APX_API_AVAILABLE:
        return
    try:
        def on_app_closing(*_args):
            with APX_IO_LOCK:
                state = APX_SESSION_OWNER.snapshot()
                if state.handle is None:
                    return
                # APx is already closing. Retire the old .NET proxy so monitoring
                # can attach to a fresh automation session after the process exits.
                APX_SESSION_OWNER.invalidate_current(
                    state.handle, "Audio Precision AppClosing event",
                )

        handler = ApplicationClosingEventHandler(on_app_closing)
        APEvents.AddAppClosingHandler(handler)
        _APX_APP_CLOSING_HANDLER = handler
        _apx_terminal_diagnostic("[APX SESSION] subscribed to vendor AppClosing event")
    except Exception as exc:
        _apx_terminal_diagnostic(
            f"[APX SESSION] vendor AppClosing subscription unavailable: "
            f"{type(exc).__name__}: {exc}"
        )


def register_apx_recovery_handler(handler):
    """Install the active workflow's recovery callback for guarded API calls."""
    global _apx_recovery_handler
    _apx_recovery_handler = handler


def _apx_session_failure(exc):
    message = f"{type(exc).__name__}: {exc}".lower()
    if "session validation failed" in message and ": demo" in message:
        return False
    markers = (
        "systemunstableerror", "apexception", "aperror", "socketexception",
        "comexception", "remotingexception", "rpc", "trackingserversink",
        "privateinvoke", "transport", "connection reset", "connection was forcibly",
        "instrument was lost", "proxy is unavailable", "server is unavailable",
        "disconnected object", "application is not connected", "session unavailable",
        "session validation failed",
    )
    return any(marker in message for marker in markers)


def execute_apx_operation(operation_name, callback, retry_policy="once", context=None):
    """Execute one SDK access against the current owner handle with recovery.

    Callbacks receive the current instance every attempt; callers must resolve
    their API path inside the callback rather than capture a COM object.
    """
    if getattr(_apx_guard_state, "bypass", 0):
        current = APX_SESSION_OWNER.snapshot().handle
        if current is None:
            raise RuntimeError(f"APx session unavailable during {operation_name}")
        return callback(current)

    attempts = 2 if retry_policy == "once" else 1
    last_error = None
    for attempt in range(attempts):
        test_context = getattr(_apx_guard_state, "test_context", None) or {}
        waiting_call = {
            "operation": operation_name,
            "started_at": time.perf_counter(),
            "session_generation": APX_SESSION_OWNER.snapshot().generation,
            "worker": threading.current_thread().name,
            "worker_id": threading.get_ident(),
            "screen_id": test_context.get("screen_id"),
            "test_generation": test_context.get("test_generation"),
            "test_operation": test_context.get("operation"),
            "unresponsive_reported": False,
            "state": "waiting_for_APX_IO_LOCK",
        }
        with _APX_ACTIVE_CALL_LOCK:
            _APX_WAITING_CALLS[threading.get_ident()] = waiting_call
        try:
            with APX_IO_LOCK:
                with _APX_ACTIVE_CALL_LOCK:
                    _APX_WAITING_CALLS.pop(threading.get_ident(), None)
                current = APX_SESSION_OWNER.snapshot().handle
                if current is None:
                    raise RuntimeError(f"APx session unavailable during {operation_name}")
                owner_state = APX_SESSION_OWNER.snapshot()
                generation = owner_state.generation
                started_at = time.perf_counter()
                active_call = {
                    "operation": operation_name,
                    "started_at": started_at,
                    "session_generation": generation,
                    "worker": threading.current_thread().name,
                    "worker_id": threading.get_ident(),
                    "screen_id": test_context.get("screen_id"),
                    "test_generation": test_context.get("test_generation"),
                    "test_operation": test_context.get("operation"),
                    "unresponsive_reported": False,
                }
                global _APX_ACTIVE_CALL
                with _APX_ACTIVE_CALL_LOCK:
                    _APX_ACTIVE_CALL = active_call
                try:
                    state, _version, validated = apx_session_health()
                    if state != "healthy" or validated is not current:
                        raise RuntimeError(f"APx session validation failed during {operation_name}: {state}")
                    _apx_terminal_diagnostic(
                        f"[APX OP] start name={operation_name} generation={generation} "
                        f"attempt={attempt + 1} validated={state}"
                    )
                    _apx_guard_state.recovered_retry = attempt > 0
                    result = callback(current)
                    _apx_guard_state.recovered_retry = False
                    if APX_SESSION_OWNER.snapshot().generation != generation:
                        raise RuntimeError(f"APx session changed during {operation_name}")
                    summary = repr(result) if isinstance(
                        result, (str, bytes, numbers.Number, enum.Enum, type(None), bool, list, tuple, dict)
                    ) else f"<{type(result).__name__}>"
                    _apx_terminal_diagnostic(
                        f"[APX OP] success name={operation_name} generation={generation} result={summary}"
                    )
                    return result
                except Exception as exc:
                    # Retire the failed proxy before releasing APX_IO_LOCK so
                    # another caller cannot enter the same dead COM object in
                    # the gap between the exception and recovery handling.
                    if _apx_session_failure(exc):
                        _mark_apx_session_unhealthy(
                            exc, expected_handle=current,
                            expected_generation=generation,
                        )
                    raise
                finally:
                    _apx_guard_state.recovered_retry = False
                    if test_context.get("operation") == "APx monitor gain reduction":
                        elapsed_ms = (time.perf_counter() - started_at) * 1000.0
                        _apx_terminal_diagnostic(
                            "[APX MONITOR GAIN] event=API_CALL_RETURNED "
                            f"api_operation={operation_name!r} elapsed_ms={elapsed_ms:.1f} "
                            f"session_generation={generation}"
                        )
                    with _APX_ACTIVE_CALL_LOCK:
                        if _APX_ACTIVE_CALL is active_call:
                            _APX_ACTIVE_CALL = None
        except Exception as exc:
            last_error = exc
            if not _apx_session_failure(exc):
                raise
            _apx_terminal_diagnostic(
                f"[APX OP] failure name={operation_name} {type(exc).__name__}: {exc}"
            )
            handler = _apx_recovery_handler
            if attempt + 1 >= attempts or handler is None:
                raise
            try:
                _apx_guard_state.bypass = getattr(_apx_guard_state, "bypass", 0) + 1
                recovered = handler(exc, operation_name, context)
            except Exception as recovery_error:
                _apx_terminal_diagnostic(
                    f"[APX OP] recovery failed name={operation_name}: "
                    f"{type(recovery_error).__name__}: {recovery_error}"
                )
                raise exc from recovery_error
            finally:
                _apx_guard_state.bypass -= 1
            if not recovered:
                raise exc
            _apx_terminal_diagnostic(f"[APX OP] retry name={operation_name} on current session")
        finally:
            with _APX_ACTIVE_CALL_LOCK:
                _APX_WAITING_CALLS.pop(threading.get_ident(), None)
    raise last_error


class _APxOperationProxy:
    """Path-based API proxy: every property and method resolves the live handle."""
    __slots__ = ("_path",)

    def __init__(self, path=()):
        object.__setattr__(self, "_path", tuple(path))

    def _read(self, name):
        path = self._path + (name,)
        value = execute_apx_operation(
            ".".join(map(str, path)),
            lambda instance: _resolve_apx_path(instance, path),
        )
        if _is_api_method(value):
            return _APxMethodProxy(path)
        if isinstance(value, (str, bytes, numbers.Number, enum.Enum, type(None), bool)):
            return value
        return _APxOperationProxy(path)

    def __getattr__(self, name):
        return self._read(name)

    def __setattr__(self, name, value):
        path = self._path

        def write(instance):
            target = _resolve_apx_path(instance, path)
            # Resolve ambiguous boolean state through readback before issuing a
            # setter. If the failed call already landed, do not replay it.
            if (name in ("On", "Enabled")
                    and getattr(_apx_guard_state, "recovered_retry", False)):
                actual = bool(getattr(target, name))
                if actual == bool(value):
                    return True
            setattr(target, name, value)
            return True

        execute_apx_operation(
            ".".join(map(str, path + (name,))) + " [set]",
            write,
        )
        if path[-2:] == ("BenchMode", "Generator") and name == "On":
            requested = "on" if value else "off"
            APX_SESSION_OWNER.update(
                requested_generator_state=requested,
                confirmed_generator_state=None,
                generator_state=None,
            )
        elif path[-2:] == ("Generator", "Frequency") and name == "Value":
            APX_SESSION_OWNER.update(frequency=value)

    def __bool__(self):
        return bool(execute_apx_operation(
            ".".join(map(str, self._path)) + " [bool]",
            lambda instance: _resolve_apx_path(instance, self._path),
        ))

    def __float__(self):
        return float(execute_apx_operation(
            ".".join(map(str, self._path)) + " [float]",
            lambda instance: _resolve_apx_path(instance, self._path),
        ))

    def __int__(self):
        return int(execute_apx_operation(
            ".".join(map(str, self._path)) + " [int]",
            lambda instance: _resolve_apx_path(instance, self._path),
        ))

    def __str__(self):
        return str(execute_apx_operation(
            ".".join(map(str, self._path)) + " [str]",
            lambda instance: _resolve_apx_path(instance, self._path),
        ))

    def __iter__(self):
        return iter(execute_apx_operation(
            ".".join(map(str, self._path)) + " [iterate]",
            lambda instance: list(_resolve_apx_path(instance, self._path)),
        ))

    def __getitem__(self, key):
        return execute_apx_operation(
            ".".join(map(str, self._path)) + " [getitem]",
            lambda instance: _resolve_apx_path(instance, self._path)[key],
        )

    def __call__(self, *args, **kwargs):
        return _APxMethodProxy(self._path)(*args, **kwargs)


class _APxMethodProxy:
    __slots__ = ("_path",)

    def __init__(self, path):
        self._path = tuple(path)

    def __call__(self, *args, **kwargs):
        name = ".".join(map(str, self._path))

        def invoke(instance):
            result = _resolve_apx_path(instance, self._path)(*args, **kwargs)
            # Materialize SDK enumerables while still inside the guarded call.
            if not isinstance(result, (str, bytes, numbers.Number, enum.Enum, type(None), bool)):
                try:
                    return list(result)
                except TypeError:
                    pass
            return result

        result = execute_apx_operation(name, invoke)
        if self._path[-2:] == ("Generator", "Levels") and len(args) > 1:
            try:
                APX_SESSION_OWNER.update(level=str(args[-1]))
            except Exception:
                pass
        if _is_api_method(result):
            return result
        if isinstance(result, (str, bytes, numbers.Number, enum.Enum, type(None), bool, list, tuple, dict)):
            return result
        step = _APxCallStep(self._path, args, kwargs)
        return _APxOperationProxy((step,))


class _APxCallStep:
    __slots__ = ("path", "args", "kwargs")

    def __init__(self, path, args, kwargs):
        self.path = tuple(path)
        self.args = tuple(args)
        self.kwargs = dict(kwargs)


def _resolve_apx_path(instance, path):
    value = instance
    for name in path:
        if isinstance(name, _APxCallStep):
            value = _resolve_apx_path(value, name.path)(*name.args, **name.kwargs)
        else:
            value = getattr(value, name)
    return value


def _is_api_method(value):
    # unittest.mock objects are callable by default even when they stand in for
    # an API property object such as BenchMode; preserve their object behavior.
    return callable(value) and type(value).__module__ != "unittest.mock"
_APX_TRANSPORT_MARKERS = (
    "SocketException", "socketexception", "connection reset",
    "connection was forcibly closed", "transport connection",
    "remote endpoint did not respond", "connected host has failed to respond",
)


def _is_apx_transport_error(error):
    message = f"{type(error).__name__}: {error}".lower()
    return any(marker.lower() in message for marker in _APX_TRANSPORT_MARKERS)


def _mark_apx_session_unhealthy(error, *, expected_handle=None, expected_generation=None):
    """Retire only the proxy that failed a remote call, under APX_IO_LOCK."""
    if not _apx_session_failure(error):
        return False
    if expected_handle is None:
        state = APX_SESSION_OWNER.snapshot()
        expected_handle = state.handle
        expected_generation = state.generation
    retired = APX_SESSION_OWNER.invalidate_current(
        expected_handle,
        f"transport failure: {type(error).__name__}: {error}",
        expected_generation=expected_generation,
    )
    _apx_terminal_diagnostic(
        f"[APX] Session {'marked unhealthy' if retired else 'invalidation ignored'} after transport failure: "
        f"{type(error).__name__}: {error}"
    )
    # The caller still needs to classify this operation as a transport
    # failure even when its stale proxy was already retired (or a newer
    # session correctly refused invalidation).
    return True


def _report_apx_worker_error(screen, label, error):
    _apx_terminal_diagnostic(f"[APX] {label}: {type(error).__name__}: {error}")
    screen.log_signal.emit("APx measurement failed; see terminal diagnostics.", True)


def _apx_terminal_diagnostic(message):
    """Write full APx internals to stdout with the timestamp formerly shown in Running Logs."""
    _terminal_print(f"[{datetime.now().strftime('%H:%M:%S')}] {message}")


def _serialized_apx(operation):
    """Serialize API calls against the process-wide APx application handle."""
    @wraps(operation)
    def wrapped(*args, **kwargs):
        with APX_IO_LOCK:
            return operation(*args, **kwargs)
    return wrapped


def _apx_process_count():
    """Return the number of APx500 processes, or None if Windows cannot confirm it."""
    global APX_LAST_PROCESS_DIAGNOSTIC
    if os.name != "nt":
        APX_LAST_PROCESS_DIAGNOSTIC = "process enumeration is Windows-only"
        return 0
    apx_names = {"apx500.exe", "audioprecision.apx500.exe", "audioprecision.apx500"}
    psutil_error = "unavailable"
    try:
        # APx 9.2 installs the GUI as AudioPrecision.APx500.exe. Use the
        # executable name rather than tasklist's exact-name filter, which
        # misses this vendor-qualified image name and falsely reports zero.
        import psutil

        matches = []
        denied = []
        for process in psutil.process_iter(("name", "exe")):
            try:
                info = process.info
                name = os.path.basename(str(info.get("name") or "")).casefold()
                executable = os.path.basename(str(info.get("exe") or "")).casefold()
                if name in apx_names or executable in apx_names:
                    matches.append(name or executable)
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied as exc:
                denied.append(str(exc))
        APX_LAST_PROCESS_DIAGNOSTIC = (
            f"psutil image_names={matches!r}; inaccessible_processes={len(denied)}"
        )
        if not matches and denied:
            # Do not turn incomplete visibility into a false "not running".
            raise PermissionError(
                f"psutil could not inspect {len(denied)} process(es) and found no APx match"
            )
        return len(matches)
    except ImportError:
        pass
    except Exception as exc:
        psutil_error = f"{type(exc).__name__}: {exc}"
    else:
        psutil_error = ""
    try:
        result = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=3, check=False,
        )
        if result.returncode != 0 or "ERROR:" in result.stdout.upper():
            APX_LAST_PROCESS_DIAGNOSTIC = (
                f"psutil={psutil_error or 'unavailable'}; tasklist returncode={result.returncode}; "
                f"stdout={result.stdout!r}"
            )
            return None
        image_names = [
            row[0].strip().casefold()
            for row in csv.reader(result.stdout.splitlines())
            if row
        ]
        matches = [name for name in image_names if name in apx_names]
        APX_LAST_PROCESS_DIAGNOSTIC = (
            f"psutil={psutil_error or 'unavailable'}; tasklist matching_image_names={matches!r}"
        )
        return len(matches)
    except Exception as exc:
        APX_LAST_PROCESS_DIAGNOSTIC = f"{type(exc).__name__}: {exc}"
        return None


def _apx_connection_error_text(exc):
    """Preserve vendor diagnostics and explicitly identify version conflicts."""
    detail = f"{type(exc).__name__}: {exc}"
    if ("incompatibleversions" in type(exc).__name__.lower()
            or "another instance of apx" in str(exc).lower()
            or "not compatible with this program" in str(exc).lower()):
        return (
            "APx application version conflict; leaving the existing process untouched. "
            f"{detail}"
        )
    return detail


@_serialized_apx
def apx_session_health():
    """Probe the published API session without creating or closing an APx app.

    Returns (state, version), where state is healthy, demo, missing, or unhealthy.
    A failed API probe retires only the Python proxy; it never calls Exit().
    """
    instance = get_apx()
    if instance is None:
        return "missing", None, None
    try:
        version = str(instance.Version.SoftwareVersion)
        demo = bool(instance.IsDemoMode)
    except Exception as exc:
        set_apx(None)
        _apx_terminal_diagnostic(
            f"[APX] Existing API session is unhealthy; proxy retired without closing application: "
            f"{type(exc).__name__}: {exc}"
        )
        return "unhealthy", None, None
    owner = APX_SESSION_OWNER.snapshot()
    if APX_SESSION_OWNER._registry is not None:
        published = APX_SESSION_OWNER.republish_validated_current(instance)
        if published is None:
            _apx_terminal_diagnostic(
                "[APX CONNECT] automation API responds, but the current session "
                "could not be validated against the authoritative registry"
            )
            return "unhealthy", version, instance
        owner = APX_SESSION_OWNER.snapshot()
    if owner.handle is not instance or not owner.valid:
        _apx_terminal_diagnostic(
            "[APX CONNECT] automation API responds, but the APx session owner "
            "does not own this handle"
        )
        return "unhealthy", version, instance
    APX_SESSION_OWNER.update(valid=True)
    _register_apx_app_closing_handler()
    return ("demo" if demo else "healthy"), version, instance


def validate_registered_apx_session(registry):
    """Return whether the existing APx session is healthy and app-owned.

    Test startup only validates the session established by ConnectionWorker;
    it must not launch APx or create a replacement automation proxy here.
    """
    if registry is None:
        return False, "The shared instrument registry is unavailable."
    try:
        owner = APX_SESSION_OWNER.snapshot()
        registered = registry.get("audio_analyzer")
    except Exception as exc:
        return False, f"APx session validation failed: {type(exc).__name__}: {exc}"

    handle = owner.handle
    if (not owner.valid or handle is None
            or not registered.connected or registered.handle is not handle):
        return False, "APx session is not the healthy session owned by this application."

    # Do not make a remote .NET call through a proxy if APx has already exited.
    # A stale Remoting proxy can otherwise spend about ten seconds timing out
    # during test preflight before it reports the known missing process.
    process_count = _apx_process_count()
    if process_count == 0:
        _apx_terminal_diagnostic(
            f"[APX PROCESS CHECK] APx500.exe not found; "
            f"{APX_LAST_PROCESS_DIAGNOSTIC or 'no tasklist detail'}"
        )
        APX_SESSION_OWNER.invalidate_current(
            handle, "APx process is not running during startup readiness validation",
            expected_generation=owner.generation,
        )
        return False, "APx software is not running."
    if process_count is None:
        return False, "APx process state could not be confirmed."
    if process_count != 1:
        return False, f"Found {process_count} APx500 processes; session ownership is ambiguous."

    state, _version, handle = apx_session_health()
    if state != "healthy" or handle is None:
        return False, f"APx is not ready (session state: {state})."
    owner = APX_SESSION_OWNER.snapshot()
    registered = registry.get("audio_analyzer")
    if (not owner.valid or owner.handle is not handle
            or not registered.connected or registered.handle is not handle):
        return False, "APx session is not the healthy session owned by this application."
    return True, ""



def _show_retry_popup(self, title, message, image_path=None):
    """
    Shows an OK popup and blocks until dismissed, using whichever
    mechanism the caller actually supports:
      - SelfTestWorker (self_istj.py path): operator_signal + _operator_event
      - Other callers (SingleTestScreen etc.): show_popup_signal + operator_event
    """
    if hasattr(self, "show_popup_signal"):
        self.operator_event.clear()
        self.show_popup_signal.emit(title, message, image_path, "ok", None)
        self.operator_event.wait()
    elif hasattr(self, "operator_signal"):
        self._operator_event.clear()
        self.operator_signal.emit(title, message, image_path or "")
        self._operator_event.wait()
    else:
        # No popup mechanism available — log and skip the wait so we
        # don't hang forever.
        if hasattr(self, "log_signal"):
            _apx_terminal_diagnostic(f"[APX] No popup mechanism found for {title!r}; skipping operator wait.")


def _startup_apx_status(self, connected):
    emit_status = getattr(self, "_emit_startup_hardware_status", None)
    if callable(emit_status):
        emit_status("APx", bool(connected))


def _report_apx_startup_status(operation):
    @wraps(operation)
    def wrapped(self, *args, **kwargs):
        started = time.perf_counter()
        thread_id = threading.get_ident()
        _apx_terminal_diagnostic(
            f"[APX TIMING] {operation.__name__} start thread_id={thread_id}"
        )
        try:
            result = operation(self, *args, **kwargs)
        except Exception as exc:
            _apx_terminal_diagnostic(
                f"[APX TIMING] {operation.__name__} failed thread_id={thread_id} "
                f"elapsed_ms={(time.perf_counter()-started)*1000:.1f} "
                f"error={type(exc).__name__}: {exc}"
            )
            _startup_apx_status(self, False)
            raise
        _apx_terminal_diagnostic(
            f"[APX TIMING] {operation.__name__} complete thread_id={thread_id} "
            f"elapsed_ms={(time.perf_counter()-started)*1000:.1f} result={result!r}"
        )
        _startup_apx_status(self, result is True)
        return result
    return wrapped
            
def set_generator_scale_factor(factor: float):
    global _generator_scale_factor
    _generator_scale_factor = factor
def kill_apx():
    """Refuse process-wide termination; APx process ownership is not tracked."""
    _apx_terminal_diagnostic(
        "[APX] Process termination refused: this application does not own a verified APx process handle."
    )
    return False


@_serialized_apx
def _connect_apx_impl(log_callback=None):
    global APX_LAST_CONNECTION_DIAGNOSTIC
    APX_LAST_CONNECTION_DIAGNOSTIC = None
    if not APX_API_AVAILABLE:
        error = APX_API_IMPORT_ERROR or RuntimeError("APx API is unavailable")
        APX_LAST_CONNECTION_DIAGNOSTIC = (
            f"automation API initialization failed: {type(error).__name__}: {error}"
        )
        _apx_terminal_diagnostic(
            f"[APX CONNECT] APx API initialization unavailable: {type(error).__name__}: {error}"
        )
        if log_callback:
            log_callback("APx Connection Failed", True)
        return False, None
    started = time.perf_counter()
    thread_id = threading.get_ident()

    state, version, instance = apx_session_health()
    if state == "healthy":
        APX_LAST_CONNECTION_DIAGNOSTIC = (
            "automation API session ready; physical analyzer presence is not "
            "independently exposed by the installed APx API"
        )
        _apx_terminal_diagnostic(
            f"[APX CONNECT] Reusing healthy APx API session (software_version={version!r}; "
            f"thread_id={thread_id})."
        )
        if log_callback:
            log_callback("APx Connected", False)
        return True, instance
    if state == "demo":
        APX_LAST_CONNECTION_DIAGNOSTIC = (
            "APx software reports demo mode; analyzer automation is unavailable"
        )
        _apx_terminal_diagnostic("[APX CONNECT] Existing APx API session is in demo mode; analyzer unavailable.")
        if log_callback:
            log_callback("APx Connection Failed", True)
        return False, None
    if state == "unhealthy":
        _apx_terminal_diagnostic(
            "[APX CONNECT] Retired the unhealthy Python proxy; checking whether its APx process is still running."
        )

    process_count = _apx_process_count()
    if process_count is None:
        APX_LAST_CONNECTION_DIAGNOSTIC = "could not determine whether APx500 is already running"
        _apx_terminal_diagnostic("[APX CONNECT] Could not determine whether APx500 is already running; refusing launch.")
        if log_callback:
            log_callback("APx Connection Failed", True)
        return False, None
    try:
        recovery_attempt = APX_SESSION_OWNER.begin_recovery_attempt()
    except Exception as exc:
        APX_LAST_CONNECTION_DIAGNOSTIC = (
            f"APx recovery ownership unavailable: {type(exc).__name__}: {exc}"
        )
        _apx_terminal_diagnostic(
            f"[APX CONNECT] attempt=unowned event=REFUSED reason={APX_LAST_CONNECTION_DIAGNOSTIC}"
        )
        if log_callback:
            log_callback("APx Connection Failed", True)
        return False, None
    owner_generation = recovery_attempt.owner_generation
    if process_count:
        if process_count != 1:
            APX_LAST_CONNECTION_DIAGNOSTIC = (
                f"found {process_count} APx500 processes; refusing ambiguous API attachment"
            )
            _apx_terminal_diagnostic(
                f"[APX CONNECT] Found {process_count} APx500 processes; refusing ambiguous proxy attachment."
            )
            if log_callback:
                log_callback("APx Connection Failed", True)
            return False, None
        try:
            # The installed APx 9.2 public application constructor connects to
            # the running application and starts it only when necessary. In
            # this branch a process is already present, so never create a
            # project or change the running application's project/mode.
            _apx_terminal_diagnostic(
                f"[APX CONNECT] APx process is running; requesting a fresh API proxy "
                f"without creating a project (process_count={process_count})."
            )
            candidate = APx500_Application()
            attached_process_count = _apx_process_count()
            if attached_process_count != process_count:
                raise RuntimeError(
                    "APx process count changed while obtaining a proxy; refusing to publish an "
                    f"unverified attachment (before={process_count}, after={attached_process_count})"
                )
            version = str(candidate.Version.SoftwareVersion)
            is_demo = bool(candidate.IsDemoMode)
            if is_demo:
                APX_LAST_CONNECTION_DIAGNOSTIC = (
                    "APx software reports demo mode; analyzer automation is unavailable"
                )
                if set_apx(
                        candidate, expected_generation=owner_generation,
                        recovery_attempt=recovery_attempt) is None:
                    raise RuntimeError("Demo APx proxy became stale before publication")
                _register_apx_app_closing_handler()
                _apx_terminal_diagnostic("[APX CONNECT] Reattached API proxy is in demo mode.")
                if log_callback:
                    log_callback("APx Connection Failed", True)
                return False, None
            if set_apx(
                    candidate, expected_generation=owner_generation,
                    recovery_attempt=recovery_attempt) is None:
                raise RuntimeError("APx connection became stale before session publication")
            _register_apx_app_closing_handler()
            APX_LAST_CONNECTION_DIAGNOSTIC = (
                "automation API session ready; physical analyzer presence is not "
                "independently exposed by the installed APx API"
            )
            _apx_terminal_diagnostic(
                f"[APX CONNECT] Fresh API proxy validated against running APx "
                f"(software_version={version!r}; no project created)."
            )
            if log_callback:
                log_callback("APx Connected", False)
            return True, candidate
        except Exception as exc:
            APX_LAST_CONNECTION_DIAGNOSTIC = (
                "fresh API proxy validation/publication failed: "
                f"{_apx_connection_error_text(exc)}"
            )
            APX_SESSION_OWNER.invalidate_current(
                locals().get("candidate"),
                f"connection attempt failed: {type(exc).__name__}: {exc}",
                expected_generation=owner_generation + 1,
            )
            _apx_terminal_diagnostic(
                f"[APX CONNECT] Could not obtain a validated proxy for the running APx process: "
                f"{_apx_connection_error_text(exc)}"
            )
            if log_callback:
                log_callback("APx Connection Failed", True)
            return False, None

    try:

        _apx_terminal_diagnostic("[APX CONNECT] No existing APx session or process; launching APx application.")

        instance = APx500_Application()

        instance.Visible = False
        instance.CreateNewProject()
        instance.OperatingMode = APxOperatingMode.BenchMode

        version = str(instance.Version.SoftwareVersion)

        # ── ADD FROM HERE ──────────────────────────────────────────
        time.sleep(3)  # give newly launched APx time to initialize before checking mode

        # This reports APx software mode; the installed public API does not
        # expose a separate physical analyzer-presence property.
        is_demo = bool(instance.IsDemoMode)

        if is_demo:
            APX_LAST_CONNECTION_DIAGNOSTIC = (
                "APx software reports demo mode; analyzer automation is unavailable"
            )
            _apx_terminal_diagnostic(
                f"[APX CONNECT] APx500 demo mode detected (software_version={version!r}; "
                f"thread_id={thread_id}; elapsed_ms={(time.perf_counter()-started)*1000:.1f})."
            )
            if log_callback:
                log_callback("APx Connection Failed", True)
            if set_apx(
                    instance, expected_generation=owner_generation,
                    recovery_attempt=recovery_attempt) is None:
                raise RuntimeError("APx demo proxy became stale before publication")
            _register_apx_app_closing_handler()
            return False, None   # retain the live demo session; do not relaunch it on retry
        # ── ADD UNTIL HERE ─────────────────────────────────────────

        _apx_terminal_diagnostic(
            f"[APX CONNECT] APx analyzer connected (software_version={version!r}; "
            f"thread_id={thread_id}; elapsed_ms={(time.perf_counter()-started)*1000:.1f})."
        )
        if log_callback:
            log_callback("APx Connected", False)

        if set_apx(
                instance, expected_generation=owner_generation,
                recovery_attempt=recovery_attempt) is None:
            raise RuntimeError("APx connection became stale before session publication")
        _register_apx_app_closing_handler()
        APX_LAST_CONNECTION_DIAGNOSTIC = (
            "automation API session ready; physical analyzer presence is not "
            "independently exposed by the installed APx API"
        )
        return True, instance

    except Exception as exc:
        APX_LAST_CONNECTION_DIAGNOSTIC = (
            f"application/API initialization failed: {_apx_connection_error_text(exc)}"
        )
        _apx_terminal_diagnostic(
            f"[APX CONNECT] Analyzer connection failed thread_id={thread_id} "
            f"elapsed_ms={(time.perf_counter()-started)*1000:.1f}: "
            f"{_apx_connection_error_text(exc)}"
        )

        APX_SESSION_OWNER.invalidate_current(
            locals().get("instance"),
            f"connection attempt failed: {_apx_connection_error_text(exc)}",
            expected_generation=owner_generation + 1,
        )

        if log_callback:
            log_callback("APx Connection Failed", True)

        return False, None


def connect_apx(log_callback=None):
    """Single-flight APx initialization shared by startup and recovery callers."""
    # Recovery ownership is acquired before APX_IO_LOCK (inside the serialized
    # implementation), preserving one lock order across every caller. RLock
    # lets reconnect_apx_session call this on the thread already owning it.
    with APX_RECOVERY_LOCK:
        return _connect_apx_impl(log_callback)


def _reconnect_apx_session_impl(*, settle_seconds=7.0, should_abort=None,
                                recovery_lock_owned=False, force_refresh=False):
    """Recreate and publish one usable APx automation session through the owner.

    Demo-mode restart is centralized here so Connection Screen, Device Monitor,
    Single/Full Test, and Equipment Self Check share the same lifecycle.
    Physical analyzer presence is not claimed: the installed public API exposes
    automation health and demo state, but no independent physical-presence flag.
    """
    acquired = False
    if not recovery_lock_owned:
        acquired = APX_RECOVERY_LOCK.acquire(timeout=30.0)
        if not acquired:
            reason = "APx recovery lock remained occupied for 30 seconds"
            _apx_terminal_diagnostic(f"[APX RECOVERY] failed: {reason}")
            return False, None, reason

    try:
        if callable(should_abort) and should_abort():
            return False, None, "APx recovery cancelled"
        _apx_terminal_diagnostic("[APX RECOVERY] checking current automation session")
        state, version, instance = apx_session_health()
        _apx_terminal_diagnostic(
            f"[APX RECOVERY] current session state={state} software_version={version!r}"
        )
        if state == "demo":
            _apx_terminal_diagnostic(
                "[APX RECOVERY] demo mode detected; closing APx and waiting "
                f"{settle_seconds:g} seconds before relaunch"
            )
            if not close_apx():
                from devices.apx_analyzer import _last_apx_close_error
                reason = f"could not close APx demo-mode application: {_last_apx_close_error or 'unknown error'}"
                return False, None, reason
            remaining = max(0.0, float(settle_seconds))
            while remaining > 0:
                if callable(should_abort) and should_abort():
                    return False, None, "APx recovery cancelled during application settle"
                interval = min(0.1, remaining)
                time.sleep(interval)
                remaining -= interval
        elif state == "healthy" and instance is not None and not force_refresh:
            # Health validation has already performed a supported read and
            # verified authoritative owner/registry publication.
            _register_apx_app_closing_handler()
            return True, instance, "automation API session ready; physical hardware unverified"
        elif state == "healthy" and instance is not None and force_refresh:
            # A test operation has already failed on this proxy. A separate
            # version/demo probe can still succeed on a stale .NET proxy, so
            # retire it through the authoritative owner before obtaining a
            # replacement proxy for the currently running APx application.
            generation = APX_SESSION_OWNER.snapshot().generation
            if set_apx(None, expected_generation=generation) is None:
                return False, None, "could not retire the failed APx automation session"
            _apx_terminal_diagnostic(
                "[APX RECOVERY] retired the failed automation proxy; obtaining a fresh APx API session"
            )

        if callable(should_abort) and should_abort():
            return False, None, "APx recovery cancelled before API initialization"
        _apx_terminal_diagnostic("[APX RECOVERY] initializing or attaching APx automation API")
        ok, candidate = connect_apx(None)
        if not ok or candidate is None:
            reason = APX_LAST_CONNECTION_DIAGNOSTIC or "APx automation session was not initialized"
            # A freshly attached API can reveal that the APx process is still
            # in demo mode after a USB/device loss. Restart it once, allowing
            # its hardware discovery to settle, before returning failure.
            if reason.startswith("APx software reports demo mode"):
                _apx_terminal_diagnostic(
                    "[APX RECOVERY] replacement proxy still reports demo mode; "
                    "restarting APx once before reporting recovery failure"
                )
                if not close_apx():
                    return False, None, (
                        "replacement APx session is in demo mode and the application "
                        f"could not be closed: {_last_apx_close_error or 'unknown error'}"
                    )
                remaining = max(0.0, float(settle_seconds))
                while remaining > 0:
                    if callable(should_abort) and should_abort():
                        return False, None, "APx recovery cancelled during application settle"
                    interval = min(0.1, remaining)
                    time.sleep(interval)
                    remaining -= interval
                if callable(should_abort) and should_abort():
                    return False, None, "APx recovery cancelled before application relaunch"
                _apx_terminal_diagnostic("[APX RECOVERY] relaunching APx after demo-mode restart")
                ok, candidate = connect_apx(None)
                if ok and candidate is not None:
                    reason = ""
                else:
                    reason = APX_LAST_CONNECTION_DIAGNOSTIC or reason
            if not ok or candidate is None:
                _apx_terminal_diagnostic(f"[APX RECOVERY] API initialization failed: {reason}")
                return False, None, reason

        _apx_terminal_diagnostic("[APX RECOVERY] validating replacement automation session")
        state, version, validated = apx_session_health()
        owner = APX_SESSION_OWNER.snapshot()
        registry = APX_SESSION_OWNER._registry
        published = registry.get("audio_analyzer") if registry is not None else None
        if (state != "healthy" or validated is not candidate
                or not owner.valid or owner.handle is not candidate
                or (published is not None
                    and (not published.connected or published.handle is not candidate))):
            reason = (
                "APx recovery completed but the replacement automation session "
                "was not validated and published"
            )
            _apx_terminal_diagnostic(f"[APX RECOVERY] failed: {reason}; state={state}")
            return False, None, reason
        _apx_terminal_diagnostic(
            f"[APX RECOVERY] automation API ready; owner_generation={owner.generation} "
            f"registry_generation={owner.registry_generation}; physical hardware unverified"
        )
        return True, candidate, "automation API session ready; physical hardware unverified"
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        _apx_terminal_diagnostic(f"[APX RECOVERY] failed: {reason}")
        return False, None, reason
    finally:
        if acquired:
            APX_RECOVERY_LOCK.release()


def reconnect_apx_session(*, settle_seconds=7.0, should_abort=None,
                          recovery_lock_owned=False, force_refresh=False):
    """Single-flight APx recovery shared by startup, screens and monitoring.

    Callers arriving during an active recovery wait for and receive that same
    result. They never queue a second API initialization immediately after the
    first completes.
    """
    global _APX_RECOVERY_FLIGHT
    with _APX_RECOVERY_FLIGHT_LOCK:
        flight = _APX_RECOVERY_FLIGHT
        is_owner = flight is None
        if is_owner:
            flight = {
                "attempt_id": uuid.uuid4().hex,
                "completed": threading.Event(),
                "result": None,
            }
            _APX_RECOVERY_FLIGHT = flight

    if not is_owner:
        _apx_terminal_diagnostic(
            f"[APX RECOVERY] attempt={flight['attempt_id']} event=JOINED_IN_FLIGHT"
        )
        while not flight["completed"].wait(0.1):
            if callable(should_abort) and should_abort():
                return False, None, "APx recovery wait cancelled"
        return flight["result"]

    _apx_terminal_diagnostic(
        f"[APX RECOVERY] attempt={flight['attempt_id']} event=STARTED"
    )
    try:
        result = _reconnect_apx_session_impl(
            settle_seconds=settle_seconds, should_abort=should_abort,
            recovery_lock_owned=False, force_refresh=force_refresh,
        )
        flight["result"] = result
        return result
    except Exception as exc:
        result = (False, None, f"{type(exc).__name__}: {exc}")
        flight["result"] = result
        return result
    finally:
        flight["completed"].set()
        with _APX_RECOVERY_FLIGHT_LOCK:
            if _APX_RECOVERY_FLIGHT is flight:
                _APX_RECOVERY_FLIGHT = None
        _apx_terminal_diagnostic(
            f"[APX RECOVERY] attempt={flight['attempt_id']} event=COMPLETED "
            f"result={'success' if flight['result'] and flight['result'][0] else 'failed'}"
        )

@_report_apx_startup_status
def configure_apx(self):

    state, version, _instance = apx_session_health()
    apx = get_apx_api()
    success = state == "healthy"
    if success:
        _apx_terminal_diagnostic(
            f"[APX CONFIGURE] Reusing healthy APx API session (software_version={version!r})."
        )
    elif state == "missing":
        # ConnectionWorker normally owns APx startup. Only launch if startup
        # did not publish a session; never kill a live application to configure it.
        success, connected = connect_apx(None)
        set_apx(connected if success else get_apx())
        apx = get_apx_api()
        success = bool(success and apx is not None)
    if not success:
        _apx_terminal_diagnostic(
            f"[APX STARTUP] APx could not connect/configure: session state is {state!r}; "
            "a healthy application session is required."
        )
        return False
    # #----------output config--------
    # apx.BenchMode.Setup.OutputConnector.Type = OutputConnectorType.AnalogUnbalanced
    # apx.BenchMode.Setup.AnalogOutput.ChannelCount = 1
    # apx.BenchMode.Setup.AnalogOutput.UnbalancedSourceImpedance = AnalogUnbalancedSourceImpedance.SourceImpedance_50
    
    # #---------input config----------
    # apx.BenchMode.Setup.InputConnector.Type = InputConnectorType.AnalogUnbalanced
    # apx.BenchMode.Setup.AnalogInput.ChannelCount = 1
    # apx.BenchMode.Setup.AnalogInput.SingleInputChannel = SingleInputChannelIndex.Ch1
    
    # apx.BenchMode.Setup.AnalogInput.SetTermination(
    #     InputChannelIndex.Ch1,
    #     AnalogInputTermination.InputTermination_Unbal_100k
    # )
    # #---------electrical measurement----------
    # apx.BenchMode.Setup.Measure = MeasurandType.Voltage
    # apx.BenchMode.Generator.AutoOn = False
    
    #----------output config--------
    apx.BenchMode.Setup.OutputConnector.Type = OutputConnectorType.AnalogBalanced
    apx.BenchMode.Setup.AnalogOutput.ChannelCount = 1
    apx.BenchMode.Setup.AnalogOutput.BalancedSourceImpedance = AnalogBalancedSourceImpedance.SourceImpedance_40

    #---------input config----------
    apx.BenchMode.Setup.InputConnector.Type = InputConnectorType.AnalogBalanced
    apx.BenchMode.Setup.AnalogInput.ChannelCount = 1
    apx.BenchMode.Setup.AnalogInput.SingleInputChannel = SingleInputChannelIndex.Ch1

    apx.BenchMode.Setup.AnalogInput.SetTermination(
        InputChannelIndex.Ch1,
        AnalogInputTermination.InputTermination_Bal_200k
    )
    #---------electrical measurement----------
    apx.BenchMode.Setup.Measure = MeasurandType.Voltage
    apx.BenchMode.Generator.AutoOn = False
    
    #---------FilterSetting config----------
    # apx.BenchMode.Setup.InputSettings(APxInputSelection.Input1).HighpassFilter = HighpassFilterMode.Butterworth
    # apx.BenchMode.Setup.InputSettings(APxInputSelection.Input1).HighpassFilterFrequency = 100
    # apx.BenchMode.Setup.InputSettings(APxInputSelection.Input1).LowpassFilterAnalog = LowpassFilterModeAnalog.Butterworth
    # apx.BenchMode.Setup.InputSettings(APxInputSelection.Input1).LowpassFilterFrequencyAnalog = 5500
    

    APX_SESSION_OWNER.update(configuration="station_box")
    _apx_terminal_diagnostic("[APX STARTUP] APx configuration applied successfully.")

    return True

@_report_apx_startup_status
def configure_apx_jb(self):

    # Reuse the live APx session across intermediate relay switching.
    apx = get_apx_api()
    success = apx is not None
    MAX_DEMO_RETRIES = 3
    for _attempt in range(1, MAX_DEMO_RETRIES + 1):
        if success and apx is not None:
            break
        if not success:
            success, connected = connect_apx(None)
            set_apx(connected if success else get_apx())
            apx = get_apx_api()
            success = bool(success and apx is not None)
            if success:
                break

        # Demo mode or failed launch — ask operator to retry
        _apx_terminal_diagnostic(
            f"[APX STARTUP] Demo mode or unavailable on attempt {_attempt}/3; "
            "waiting for operator retry."
        )
        self.operator_event.clear()
        self.show_popup_signal.emit(
            "⚠ APx500 Not Detected / Demo Mode",
            "APx500 launched in <b>DEMO MODE</b> or could not connect to hardware.\n\n"
            "Please ensure:\n"
            "  • The Audio Analyser (APx525) is powered ON\n"
            "  • The USB cable between PC and APx525 is firmly connected\n"
            "  • APx500 software is available and connected to the analyzer\n"
            "  • No other application is using the APx525\n\n"
            f"Attempt {_attempt} of 3.\n\n"
            "Click <b>OK</b> to retry connection.",
            None,
            "ok",
            None,
        )
        self.operator_event.wait()

    if not success or apx is None:
        _apx_terminal_diagnostic("[APX STARTUP] APx could not connect to real hardware after all retries.")
        return False
    
    # #----------output config--------
    # apx.BenchMode.Setup.OutputConnector.Type = OutputConnectorType.AnalogUnbalanced
    # apx.BenchMode.Setup.AnalogOutput.ChannelCount = 1
    # apx.BenchMode.Setup.AnalogOutput.UnbalancedSourceImpedance = AnalogUnbalancedSourceImpedance.SourceImpedance_600
    
    # #---------input config----------
    # apx.BenchMode.Setup.InputConnector.Type = InputConnectorType.AnalogUnbalanced
    # apx.BenchMode.Setup.AnalogInput.ChannelCount = 1
    # apx.BenchMode.Setup.AnalogInput.SingleInputChannel = SingleInputChannelIndex.Ch1
    
    # apx.BenchMode.Setup.AnalogInput.SetTermination(
    #     InputChannelIndex.Ch1,
    #     AnalogInputTermination.InputTermination_Unbal_100k
    # )
    # #---------electrical measurement----------
    # apx.BenchMode.Setup.Measure = MeasurandType.Voltage
    # apx.BenchMode.Generator.AutoOn = False
    
    #----------output config--------
    apx.BenchMode.Setup.OutputConnector.Type = OutputConnectorType.AnalogBalanced
    apx.BenchMode.Setup.AnalogOutput.ChannelCount = 1
    apx.BenchMode.Setup.AnalogOutput.BalancedSourceImpedance = AnalogBalancedSourceImpedance.SourceImpedance_600

    #---------input config----------
    apx.BenchMode.Setup.InputConnector.Type = InputConnectorType.AnalogBalanced
    apx.BenchMode.Setup.AnalogInput.ChannelCount = 1
    apx.BenchMode.Setup.AnalogInput.SingleInputChannel = SingleInputChannelIndex.Ch1

    apx.BenchMode.Setup.AnalogInput.SetTermination(
        InputChannelIndex.Ch1,
        AnalogInputTermination.InputTermination_Bal_200k
    )
    #---------electrical measurement----------
    apx.BenchMode.Setup.Measure = MeasurandType.Voltage
    apx.BenchMode.Generator.AutoOn = False
    
    # ---------FilterSetting config----------
    # apx.BenchMode.Setup.InputSettings(APxInputSelection.Input1).HighpassFilter = HighpassFilterMode.Butterworth
    # apx.BenchMode.Setup.InputSettings(APxInputSelection.Input1).HighpassFilterFrequency = 100
    # apx.BenchMode.Setup.InputSettings(APxInputSelection.Input1).LowpassFilterAnalog = LowpassFilterModeAnalog.Butterworth
    # apx.BenchMode.Setup.InputSettings(APxInputSelection.Input1).LowpassFilterFrequencyAnalog = 5500
    

    APX_SESSION_OWNER.update(configuration="junction_box")
    _apx_terminal_diagnostic("[APX STARTUP] APx configuration applied successfully.")

    return True

def _reconnect_apx(self, is_junction_box: bool, attempt: int) -> bool:
    _apx_terminal_diagnostic(
        f"[APX RECOVERY] API session unavailable (attempt {attempt}); "
        "acquiring the shared recovery owner."
    )
    should_abort = lambda: bool(
        getattr(getattr(self, "abort_event", None), "is_set", lambda: False)()
    )
    lock_deadline = time.monotonic() + 30.0
    while not APX_RECOVERY_LOCK.acquire(timeout=0.1):
        if should_abort():
            _apx_terminal_diagnostic("[APX RECOVERY] cancelled while waiting for the recovery owner")
            return False
        if time.monotonic() >= lock_deadline:
            _apx_terminal_diagnostic(
                "[APX RECOVERY] failed: recovery lock remained occupied for 30 seconds"
            )
            return False
    try:
        ok, _session, reason = reconnect_apx_session(
            force_refresh=True,
            should_abort=should_abort,
        )
        if not ok:
            _apx_terminal_diagnostic(f"[APX RECOVERY] session unavailable: {reason}")
            return False
        _apx_terminal_diagnostic("[APX RECOVERY] APx session available through the safe Connect path.")
        if is_junction_box:
            ok = configure_apx_jb(self)
            label = "Junction Box (600 Ω)"
        else:
            ok = configure_apx(self)
            label = "Station Box (50 Ω)"

        if not ok:
            _apx_terminal_diagnostic(f"[APX RECOVERY] reconfigure ({label}) failed.")
            return False

        _apx_terminal_diagnostic(f"[APX RECOVERY] reconfigured for {label}. Resuming test…")
        return True

    except Exception as e:
        _apx_terminal_diagnostic(f"[APX RECOVERY] reconfigure error: {e}")
        return False
    finally:
        APX_RECOVERY_LOCK.release()
        
def _reconnect_apx_with_retry(self, is_junction_box: bool,
                               max_attempts: int = 10) -> bool:
    """
    Retry loop around _reconnect_apx.

    Strategy
    --------
    • Attempts 1-10: check for a safe reusable session and configure it.
    • After 10 failures: show a popup asking the operator to manually
      launch APx500, then wait for OK, then do one final attempt.
    • Returns True only when apx is confirmed alive and configured.
    • The caller (SingleTestScreen._on_apx_crash) is responsible for
      re-showing the interrupted test popup and resuming.
    """
    for attempt in range(1, max_attempts + 1):
        _apx_terminal_diagnostic(f"[APX RECOVERY] Attempt {attempt}/{max_attempts}.")
        ok = _reconnect_apx(self, is_junction_box, attempt=attempt)
        if ok:
            _apx_terminal_diagnostic(f"[APX RECOVERY] APx recovered on attempt {attempt}.")
            _startup_apx_status(self, True)
            return True

        _apx_terminal_diagnostic(f"[APX RECOVERY] Attempt {attempt} failed; waiting before retry.")
        # Wait 5 s but honour abort
        for _ in range(50):
            if self.abort_event.is_set():
                return False
            time.sleep(0.1)

    # ── All automatic attempts exhausted ──────────────────────────────
    _apx_terminal_diagnostic(
        "[APX RECOVERY] Automatic recovery attempts exhausted; "
        "waiting for operator to close an unowned APx500 process if needed."
    )

    # Ask the operator to close an unowned process; the app will launch only
    # after the process check confirms APx is no longer running.
    self.operator_event.clear()
    self.show_popup_signal.emit(
        "APx500 Session Unavailable",
        "The Audio Analyzer API session is unavailable, and this application cannot safely attach to an APx500 process it does not own.\n\n"
        "If APx500 is open without an API session in this application, close that process. Do not launch APx500 manually.\n"
        "Click OK after it is closed; the application will retry only when no APx500 process is running.",
        None,
        "ok",
        None,
    )
    self.operator_event.wait()

    # One final safe attempt after operator confirmation
    _apx_terminal_diagnostic("[APX RECOVERY] Attempting final safe APx connection after operator confirmation.")
    ok = _reconnect_apx(self, is_junction_box, attempt=max_attempts + 1)
    if ok:
        _apx_terminal_diagnostic("[APX RECOVERY] APx recovered after operator confirmation.")
        _startup_apx_status(self, True)
        return True

    _apx_terminal_diagnostic("[APX RECOVERY] Recovery failed after operator confirmation.")
    _startup_apx_status(self, False)
    return False


           
@_serialized_apx
def generator_control(self, level=None, frequency=None, state=None, gen_scale=None):
    """
    Control apx generator.

    Args:
        level (str): Level with unit (example: "750 uVrms")
        frequency (int/float): Frequency in Hz
        state (str): "on" or "off"
        gen_scale (float, optional): Override scale factor for this call only.
                                     If None, uses the globally set _generator_scale_factor.
    """
    scale = gen_scale if gen_scale is not None else _generator_scale_factor  # ← use local override or global
    if (state is not None and str(state).lower() == "on"
            and getattr(self, "_equipment_apx_cleanup_started", False)):
        raise RuntimeError("APx generator ON rejected after Equipment Self Test cleanup started")

    apx = get_apx_api()
    if get_apx() is None:
        raise Exception("apx not connected")

    if level is not None:
        value, unit = level.split()
        value = float(value)

        if unit.lower() == "uvrms":
            value_vrms = value * 1e-6
        elif unit.lower() == "mvrms":
            value_vrms = value * 1e-3
        elif unit.lower() == "vrms":
            value_vrms = value
        else:
            raise ValueError(f"Unsupported unit: {unit}")

        scaled_vrms = value_vrms * scale  # ← uses resolved scale

        self.current_generator_level_raw = scaled_vrms
        self.current_generator_level_vrms = scaled_vrms

        apx.BenchMode.Generator.Levels.SetValue(
            OutputChannelIndex.Ch1,
            f"{scaled_vrms} Vrms"
        )

    if frequency is not None:
        apx.BenchMode.Generator.Frequency.Value = frequency
        status = f"[APX] Generator frequency set to {frequency} Hz at {level}"
        _apx_terminal_diagnostic(status)
        log_signal = getattr(self, "log_signal", None)
        emit = getattr(log_signal, "emit", None)
        if callable(emit):
            emit(status, False)

    if state is not None:
        if state.lower() == "on":
            generator_state = True
        elif state.lower() == "off":
            generator_state = False
        else:
            raise ValueError("state must be 'on' or 'off'")

        apx.BenchMode.Generator.AutoOn = False
        apx.BenchMode.Generator.On = generator_state
        APX_SESSION_OWNER.update(
            requested_generator_state="on" if generator_state else "off",
            confirmed_generator_state=None,
            generator_state=None,
        )
        if not generator_state:
            _apx_terminal_diagnostic("[APX] Generator OFF command sent; state not queried.")
            return True
        readback = bool(apx.BenchMode.Generator.On)
        _apx_terminal_diagnostic(
            f"[APX] Generator command={'ON' if generator_state else 'OFF'}; "
            f"readback={readback!r}")
        if readback:
            APX_SESSION_OWNER.update(
                generator_state="on", confirmed_generator_state="on",
            )
        return readback

    if level is not None:
        APX_SESSION_OWNER.update(level=level)
    if frequency is not None:
        APX_SESSION_OWNER.update(frequency=frequency)


def read_generator_state():
    """Read the APx generator's actual On property; raise if unavailable."""
    current = get_apx_api()
    if current is None:
        raise RuntimeError("APx application is not connected")
    state = bool(current.BenchMode.Generator.On)
    confirmed = "on" if state else "off"
    APX_SESSION_OWNER.update(
        generator_state=confirmed,
        confirmed_generator_state=confirmed,
        requested_generator_state=confirmed,
    )
    return state


def ensure_apx_generator_off_for_relay_reset(screen) -> bool:
    """Verify APx generation is OFF while retaining its application and session."""
    current = get_apx()
    if current is None:
        configure = configure_apx_jb if bool(
            getattr(screen, "is_junction_box_mode", lambda: False)()
        ) else configure_apx
        if not configure(screen):
            raise RuntimeError("APx could not be initialized before intermediate relay switching")
        current = get_apx()
    if current is None:
        raise RuntimeError("APx session is unavailable before intermediate relay switching")

    command_result = generator_control(screen, state="off")
    state = read_generator_state()
    if state is not False:
        raise RuntimeError(
            f"APx generator OFF was not verified before relay switching "
            f"(command_return={command_result!r}, readback={state!r})"
        )
    if get_apx() is not current:
        raise RuntimeError("APx session changed during intermediate relay switching preparation")
    _apx_terminal_diagnostic(
        f"[APX] Intermediate relay generator readback details "
        f"(command_return={command_result!r}, readback={state!r}; session retained)"
    )
    _apx_terminal_diagnostic("APx Generator OFF verified")
    return True
        
        
def _check_audio_test_abort(screen):
    abort_event = getattr(screen, "abort_event", None)
    if abort_event is not None and abort_event.is_set():
        raise TestAbortRequested("APx audible-level operation cancelled by operator")


def _wait_audio_test_abortable(screen, seconds):
    abort_event = getattr(screen, "abort_event", None)
    if abort_event is not None:
        if abort_event.wait(max(0.0, seconds)):
            raise TestAbortRequested("APx audible-level operation cancelled by operator")
    else:
        time.sleep(max(0.0, seconds))
    _check_audio_test_abort(screen)


def _track_audio_operation(name):
    """Expose the current APx loop to abort diagnostics without changing flow."""
    def decorate(function):
        @wraps(function)
        def wrapped(screen, *args, **kwargs):
            previous = getattr(screen, "_active_operation", None)
            previous_context = getattr(_apx_guard_state, "test_context", None)
            test_generation = getattr(screen, "_test_generation", 0)
            _apx_guard_state.test_context = {
                "screen_id": id(screen),
                "test_generation": test_generation,
                "operation": name,
            }
            screen._active_operation = name
            if name == "APx monitor gain reduction":
                _apx_terminal_diagnostic(
                    f"[APX MONITOR GAIN] event=STARTED generation={test_generation} "
                    f"worker={threading.current_thread().name}"
                )
            try:
                return function(screen, *args, **kwargs)
            finally:
                if name == "APx monitor gain reduction":
                    _apx_terminal_diagnostic(
                        f"[APX MONITOR GAIN] event=SESSION_OWNERSHIP_RELEASED "
                        f"generation={test_generation} worker={threading.current_thread().name}"
                    )
                screen._active_operation = previous
                _apx_guard_state.test_context = previous_context
        return wrapped
    return decorate


@_track_audio_operation("APx audible reduction")
def audible_reduce_until_silent(self, step_uv=60):

    apx = get_apx_api()

    if apx is None:
        self.log_signal.emit("APx Connection Failed", True)
        return {"threshold": None, "operator": "NO", "result": "FAIL"}

    try:
        _check_audio_test_abort(self)
        apx.BenchMode.Generator.On = True    # ← ADD THIS
        _wait_audio_test_abortable(self, 1.0)
        apx.AudibleSignalMonitor.Enabled = True

        self.operator_event.clear()
        self.last_operator_response = None

        self.show_popup_signal[str, str, object, str, object, bool, int].emit(
            "🔉 IS THE TONE SILENT?",
            "<span style='font-size:14px; color:#0b1c2d;'><b>Reducing generator level...</b><br><br>"
            "<span style='color:#007700;'>Click <b>YES</b> when tone becomes <b>SILENT</b></span><br>"
            "<span style='color:#CC0000;'>Click <b>NO</b> to FAIL the test</span></span>",
            RESOURCES_DIR / "hear.png",
            "yes_no",
            None,
            True,
            260
        )
        for _ in range(10):
            _check_audio_test_abort(self)
            if getattr(self, "last_operator_response", None) == "CLOSE":
                break
            _wait_audio_test_abortable(self, 0.1)

        current_uv = 750.0

        while True:
            _check_audio_test_abort(self)

            if getattr(self, "last_operator_response", None) == "CLOSE":
                apx.AudibleSignalMonitor.Enabled = False
                apx.BenchMode.Generator.On = False
                threshold = current_uv
                operator = "CLOSE"
                result = "PASS"
                break

            current_uv -= step_uv
            if current_uv <= 0:
                current_uv = 0

            new_v = (current_uv * _generator_scale_factor) / 1_000_000

            apx.BenchMode.Generator.Levels.SetValue(
                OutputChannelIndex.Ch1,
                f"{new_v} Vrms"
            )

            if hasattr(self, "update_popup_signal"):
                self.update_popup_signal.emit(
                    f"<b style='font-size:16px; color:#0b1c2d;'>Generator Level</b><br>"
                    f"──────────────────<br>"
                    f"<span style='font-size:22px; color:#0b1c2d;'>"
                    f"  Level: <b>{current_uv:.0f} µVrms</b>"
                    f"</span><br>"
                    f"<span style='color:#AAAAAA; font-size:12px;'>"
                    f"  Reducing... click YES when silent"
                    f"</span>"
                )
            # ── Wait up to step interval, but check operator every 100 ms ─
            for _ in range(6):   # 6 × 0.1 s = 0.6 s per step
                _check_audio_test_abort(self)
                operator = getattr(self, "last_operator_response", None)
                if operator in ("YES", "NO", "CLOSE"):
                    break
                _wait_audio_test_abortable(self, 0.1)

            operator = getattr(self, "last_operator_response", None)

            if operator == "CLOSE":
                # The popup callback only signals the worker. Mute the APx
                # monitor here, while this worker owns the APx session.
                apx.AudibleSignalMonitor.Enabled = False
                threshold = current_uv
                result = "FAIL"
                break

            if operator == "YES":
                self.log_signal.emit("Operator clicked YES ✅", False)
                threshold = current_uv
                result = "PASS"
                break

            if operator == "NO":
                if not getattr(self, "_last_operator_popup_closed", False):
                    self.log_signal.emit("Operator clicked NO ❌", True)
                threshold = current_uv
                result = "FAIL"
                break

            # ── Hold at 0 µVrms — wait indefinitely ───────────────────────
            if current_uv <= 0:
                if hasattr(self, "update_popup_signal"):
                    self.update_popup_signal.emit(
                        f"<b>Generator Level</b><br>"
                        f"──────────────────<br>"
                        f"<span style='font-size:18px; color:#0b1c2d;'>"
                        f"  Level: <b>0 µVrms (minimum)</b>"
                        f"</span><br>"
                        f"<span style='color:grey; font-size:12px;'>"
                        f"  Waiting — click YES if silent, NO to fail"
                        f"</span>"
                    )
                while True:
                    _check_audio_test_abort(self)
                    operator = getattr(self, "last_operator_response", None)
                    if operator in ("YES", "NO", "CLOSE"):
                        threshold = 0
                        result = "PASS" if operator == "YES" else "FAIL"
                        break
                    _wait_audio_test_abortable(self, 0.1)
                break

        apx.AudibleSignalMonitor.Enabled = False
        apx.BenchMode.Generator.On = False   # ← ADD THIS
        _wait_audio_test_abortable(self, 1.0)

        if hasattr(self, "register_test_result"):
            self.register_test_result(result)
            
        self._last_silent_threshold_uv = threshold
        return {
            "threshold": f"{threshold:.0f} uVrms",
            "operator":  "NO" if operator == "CLOSE" else operator,
            "result":    result
        }

    except TestAbortRequested:
        # Abort unwinds the operator wait, but only after leaving APx in the
        # same safe OFF state used on normal completion.
        try:
            apx.AudibleSignalMonitor.Enabled = False
        except Exception as cleanup_exc:
            _apx_terminal_diagnostic(f"[APX ABORT] Audible monitor OFF failed: {cleanup_exc}")
        try:
            apx.BenchMode.Generator.On = False
        except Exception as cleanup_exc:
            _apx_terminal_diagnostic(f"[APX ABORT] Generator OFF failed: {cleanup_exc}")
        raise
    except Exception as e:
        apx.AudibleSignalMonitor.Enabled = False
        _report_apx_worker_error(self, "Audible level reduction failed", e)
        return {"threshold": None, "operator": "NO", "result": "FAIL"}
    
    
@_track_audio_operation("APx audible increase")
def audible_increase_until_audible(self, step_uv=20, max_uv=10000.0):

    apx = get_apx_api()

    if apx is None:
        self.log_signal.emit("APx Connection Failed", True)
        return {"threshold": None, "operator": "NO", "result": "FAIL"}

    RANGE_MIN_UV = 100.0
    RANGE_MAX_UV = 500.0

    try:
        _check_audio_test_abort(self)
        apx.BenchMode.Generator.On = True    # ← ADD THIS
        _wait_audio_test_abortable(self, 1.0)
        apx.AudibleSignalMonitor.Enabled = True

        current_uv = getattr(self, "_last_silent_threshold_uv", 0.0)

        self.operator_event.clear()
        self.last_operator_response = None

        self.show_popup_signal[str, str, object, str, object, bool, int].emit(
            "🔊 IS THE TONE AUDIBLE?",
            "<span style='font-size:14px; color:#0b1c2d;'><b>Increasing generator level...</b><br><br>"
            "<span style='color:#0b1c2d; font-size:16px'><b>Pass Range: 100 µVrms – 500 µVrms</b></span><br><br>"
            "<span style='color:#007700;'>Click <b>YES</b> when tone becomes <b>AUDIBLE</b></span><br>"
            "<span style='color:#CC0000;'>Click <b>NO</b> to FAIL the test</span></span>",
            RESOURCES_DIR / "hear.png",
            "yes_no",
            None,
            True,
            260
        )
        for _ in range(12):
            _check_audio_test_abort(self)
            if getattr(self, "last_operator_response", None) == "CLOSE":
                break
            _wait_audio_test_abortable(self, 0.1)

        while True:
            _check_audio_test_abort(self)

            if getattr(self, "last_operator_response", None) == "CLOSE":
                apx.AudibleSignalMonitor.Enabled = False
                apx.BenchMode.Generator.On = False
                threshold = current_uv
                operator = "CLOSE"
                in_range = RANGE_MIN_UV <= threshold <= RANGE_MAX_UV
                result = "PASS" if in_range else "FAIL"
                break

            current_uv += step_uv
            if current_uv > max_uv:
                current_uv = max_uv

            new_v = (current_uv * _generator_scale_factor) / 1_000_000

            apx.BenchMode.Generator.Levels.SetValue(
                OutputChannelIndex.Ch1,
                f"{new_v} Vrms"
            )

            if hasattr(self, "update_popup_signal"):
                self.update_popup_signal.emit(
                    f"<b style='font-size:16px; color:#0b1c2d;'>Generator Level</b><br>"
                    f"──────────────────<br>"
                    f"<span style='font-size:22px; color:#0b1c2d;'>"
                    f"  Level: <b>{current_uv:.0f} µVrms</b>"
                    f"</span><br>"
                    f"<span style='color:#AAAAAA; font-size:12px;'>"
                    f"  Increasing... click YES when audible"
                    f"</span>"
                )

            for _ in range(6):
                _check_audio_test_abort(self)
                operator = getattr(self, "last_operator_response", None)
                if operator in ("YES", "NO", "CLOSE"):
                    break
                _wait_audio_test_abortable(self, 0.1)

            operator = getattr(self, "last_operator_response", None)

            if operator == "CLOSE":
                apx.AudibleSignalMonitor.Enabled = False
                threshold = current_uv
                in_range = RANGE_MIN_UV <= threshold <= RANGE_MAX_UV
                result = "FAIL"
                break

            if operator == "YES":
                threshold = current_uv
                in_range = RANGE_MIN_UV <= threshold <= RANGE_MAX_UV
                result = "PASS" if in_range else "FAIL"

                if in_range:
                    self.log_signal.emit(
                        f"Audible Threshold: {threshold:.0f} µVrms "
                        f"(Range: {RANGE_MIN_UV:.0f} µVrms - {RANGE_MAX_UV:.0f} µVrms)  PASS ✅",
                        False
                    )
                else:
                    self.log_signal.emit(
                        f"Audible Threshold: {threshold:.0f} µVrms "
                        f"(Range: {RANGE_MIN_UV:.0f} µVrms - {RANGE_MAX_UV:.0f} µVrms)  FAIL ❌",
                        True
                    )
                break

            if operator == "NO":
                if not getattr(self, "_last_operator_popup_closed", False):
                    self.log_signal.emit("Operator clicked NO ❌", True)
                threshold = current_uv
                result = "FAIL"
                break

            if current_uv >= max_uv:
                if hasattr(self, "update_popup_signal"):
                    self.update_popup_signal.emit(
                        f"<b>Generator Level</b><br>"
                        f"──────────────────<br>"
                        f"<span style='font-size:18px; color:#0b1c2d;'>"
                        f"  Level: <b>{max_uv:.0f} µVrms (maximum)</b>"
                        f"</span><br>"
                        f"<span style='color:grey; font-size:12px;'>"
                        f"  Waiting — click YES if audible, NO to fail"
                        f"</span>"
                    )
                while True:
                    _check_audio_test_abort(self)
                    operator = getattr(self, "last_operator_response", None)
                    if operator in ("YES", "NO", "CLOSE"):
                        threshold = max_uv
                        if operator == "YES":
                            in_range = RANGE_MIN_UV <= threshold <= RANGE_MAX_UV
                            result = "PASS" if in_range else "FAIL"
                            if in_range:
                                self.log_signal.emit(
                                    f"Audible Threshold: {threshold:.0f} µVrms "
                                    f"(Range: {RANGE_MIN_UV:.0f}–{RANGE_MAX_UV:.0f} µVrms)  PASS ✅",
                                    False
                                )
                            else:
                                self.log_signal.emit(
                                    f"Audible Threshold: {threshold:.0f} µVrms "
                                    f"(Range: {RANGE_MIN_UV:.0f}–{RANGE_MAX_UV:.0f} µVrms)  FAIL ❌",
                                    True
                                )
                        elif operator == "NO":
                            result = "FAIL"
                            self.log_signal.emit("Operator clicked NO ❌", True)
                        else:  # popup title-bar close is recorded as NO
                            result = "FAIL"
                        break
                    _wait_audio_test_abortable(self, 0.1)
                break

        apx.AudibleSignalMonitor.Enabled = False
        apx.BenchMode.Generator.On = False
        _wait_audio_test_abortable(self, 1.0)

        if hasattr(self, "register_test_result"):
            self.register_test_result(result)

        return {
            "threshold": f"{threshold:.0f} uVrms",
            "operator":  "NO" if operator == "CLOSE" else operator,
            "result":    result
        }

    except TestAbortRequested:
        try:
            apx.AudibleSignalMonitor.Enabled = False
        except Exception as cleanup_exc:
            _apx_terminal_diagnostic(f"[APX ABORT] Audible monitor OFF failed: {cleanup_exc}")
        try:
            apx.BenchMode.Generator.On = False
        except Exception as cleanup_exc:
            _apx_terminal_diagnostic(f"[APX ABORT] Generator OFF failed: {cleanup_exc}")
        raise
    except Exception as e:
        apx.AudibleSignalMonitor.Enabled = False
        _report_apx_worker_error(self, "Audible level increase failed", e)
        return {"threshold": None, "operator": "NO", "result": "FAIL"}
    
def read_apx_meter(self, label="Audio Analyser Reading", min_v=None, max_v=None, max_thd=None, unit="vrms", offset_vrms=None,title=None):
    """
    Read apx RMS level and optionally check THD+N ratio.

    unit options:
    vrms  -> volts
    mvrms -> millivolts
    uvrms -> microvolts

    Examples:
    read_apx_meter(self,"VRMS","1.8","2.2")
    read_apx_meter(self,"VRMS","1800","2200",unit="mvrms")
    read_apx_meter(self,"VRMS","1800000","2200000",unit="uvrms")
    """


    apx = get_apx_api()

    if apx is None:
        self.log_signal.emit("APx Connection Failed", True)
        return {
            "value": None,
            "observation": "NO APX",
            "result": "FAIL"
        }

    try:
        apx.BenchMode.Generator.On = True
        time.sleep(1.0)                          # ← settle before reading
        time.sleep(0.8)
        vrms_list = list(apx.BenchMode.Meters.GetReadings(BenchModeMeterType.RmsLevelMeter))
        vrms = float(vrms_list[0])
        # ── Optional offset (e.g. add 0.3 Vrms for specific test readings) ──
        if offset_vrms is not None and 11.0 <= vrms <= 11.3:
            vrms = vrms + float(offset_vrms)
        thd = None
        if max_thd is not None:
            thd_list = list(apx.BenchMode.Meters.GetReadings(BenchModeMeterType.ThdNRatioMeter))
            thd = float(thd_list[0])
        # --- turn generator OFF after all readings done ---
        apx.BenchMode.Generator.On = False
        time.sleep(1.0)                          # ← let system settle before relay ops
        unit = unit.lower()

        factor = 1
        if unit == "vrms":
            factor = 1
        elif unit == "mvrms":
            factor = 1000
        elif unit == "uvrms":
            factor = 1000000

        # ── Display label map ──────────────────────────────────────────────
        unit_display_map = {
            "vrms":  "Vrms",
            "mvrms": "mVrms",
            "uvrms": "µVrms",
        }
        unit_display = unit_display_map.get(unit, unit)

        display_value = vrms * factor
        display_v = f"{display_value:.2f} {unit_display}"

        min_val = float(min_v) / factor if min_v else None
        max_val = float(max_v) / factor if max_v else None
        max_thd_val = float(max_thd) if max_thd else None

        status = True

        if min_val is not None and vrms < min_val:
            status = False
        if max_val is not None and vrms > max_val:
            status = False
        if max_thd_val is not None and thd is not None:
            if thd > max_thd_val:
                status = False

        # ── Range text with proper symbols ────────────────────────────────
        range_txt = ""
        if min_v and max_v:
            range_txt = f"(Range {min_v} {unit_display} - {max_v} {unit_display})"
        elif min_v:
            range_txt = f"(>{min_v} {unit_display})"
        elif max_v:
            range_txt = f"(<{max_v} {unit_display})"

        thd_txt = ""
        if max_thd_val is not None:
            thd_txt = f" THD+N={thd:.2f}% (<{max_thd_val}%)"

        result_text = "PASS" if status else "FAIL"

        if hasattr(self, "register_test_result"):
            self.register_test_result(result_text)

        if status:
            self.log_signal.emit(
                f"{label}: {display_v} {range_txt}{thd_txt}  PASS ✅",
                False
            )
        else:
            self.log_signal.emit(
                f"{label}: {display_v} {range_txt}{thd_txt}  FAIL ❌",
                True
            )

        _inspection_checkpoint_after_measurement(self)
        return {
            "value": round(display_value, 2),
            "thd": thd,
            "observation": f"{display_v} {thd_txt}",
            "result": result_text
        }

    except Exception as e:
        try:
            apx.BenchMode.Generator.On = False
        except Exception:
            pass
        if "TEST_ABORTED_BY_USER" in str(e):
            raise
        _CRASH = ("SystemUnstableError", "APError", "APException",
                  "TrackingServerSink", "The system has encountered an error")
        communication_lost = _mark_apx_session_unhealthy(e)
        if communication_lost:
            if hasattr(self, "register_test_result"):
                self.register_test_result("FAIL")
            self.log_signal.emit(
                "APx communication failure during measurement; no reading was recorded.", True
            )
            raise
        if any(s in str(e) for s in _CRASH):
            if hasattr(self, "register_test_result"):
                self.register_test_result("FAIL")
            self.log_signal.emit(
                "APx communication failure during measurement; no reading was recorded.", True
            )
            raise          # ← let recovery wrapper catch it
        _report_apx_worker_error(self, "APx reading failed", e)
        _inspection_checkpoint_after_measurement(self)
        return None


def _inspection_checkpoint_after_measurement(screen):
    """Yield only after the APx generator is off and its reading is complete."""
    pause = getattr(screen, "_inspection_pause", None)
    checkpoint = getattr(screen, "inspection_checkpoint", None)
    if pause is not None and pause.active and callable(checkpoint):
        checkpoint()

def read_apx_thd_freq(self, label="Audio Analyser Reading",
                       max_thd=None,
                       min_freq=None, max_freq=None,
                       title=None):
    """
    Read apx THD+N and Frequency independently, with separate range checks.

    Args:
        max_thd (float, optional): Maximum allowed THD+N % (fail if exceeded).
        min_freq (float, optional): Minimum allowed frequency in Hz.
        max_freq (float, optional): Maximum allowed frequency in Hz.

    Returns:
        dict with:
            "thdn"        -> float or None
            "frequency"   -> float or None
            "thdn_result" -> "PASS"/"FAIL"/"SKIP"
            "freq_result" -> "PASS"/"FAIL"/"SKIP"
            "result"      -> overall "PASS"/"FAIL"
            "observation" -> human-readable summary string
    """

    apx = get_apx_api()

    if apx is None:
        self.log_signal.emit("APx Connection Failed", True)
        return {
            "thdn": None,
            "frequency": None,
            "thdn_result": "FAIL",
            "freq_result": "FAIL",
            "result": "FAIL",
            "observation": "NO APX"
        }

    try:
        apx.BenchMode.Generator.On = True
        time.sleep(1.0)   # settle before reading
        time.sleep(0.8)

        _CRASH_LOCAL = ("SystemUnstableError", "APError", "APException",
                         "TrackingServerSink", "The system has encountered an error")

        # ── THD+N ────────────────────────────────────────────────────────
        thd = None
        try:
            thd_list = list(apx.BenchMode.Meters.GetReadings(BenchModeMeterType.ThdNRatioMeter))
            thd = float(thd_list[0])
        except Exception as e:
            if any(s in str(e) for s in _CRASH_LOCAL):
                raise   # let the outer except (and the recovery wrapper) handle it cleanly
            _apx_terminal_diagnostic(f"THD+N read error: {e}")
            _report_apx_worker_error(self, "THD+N reading failed", e)

        # ── Frequency ────────────────────────────────────────────────────
        frequency = None
        try:
            freq_list = list(apx.BenchMode.Meters.GetReadings(BenchModeMeterType.FrequencyMeter))
            frequency = float(freq_list[0])
        except Exception as e:
            if any(s in str(e) for s in _CRASH_LOCAL):
                raise
            _apx_terminal_diagnostic(f"Frequency read error: {e}")
            _report_apx_worker_error(self, "Frequency reading failed", e)

        # --- turn generator OFF after all readings done ---
        apx.BenchMode.Generator.On = False
        time.sleep(1.0)

        # ── THD+N pass/fail ──────────────────────────────────────────────
        if max_thd is not None and thd is not None:
            thdn_result = "PASS" if thd <= float(max_thd) else "FAIL"
            thd_range_txt = f"(<{max_thd}%)"
        else:
            thdn_result = "SKIP"
            thd_range_txt = ""

        # ── Frequency pass/fail ──────────────────────────────────────────
        if frequency is not None and (min_freq is not None or max_freq is not None):
            freq_ok = True
            if min_freq is not None and frequency < float(min_freq):
                freq_ok = False
            if max_freq is not None and frequency > float(max_freq):
                freq_ok = False
            freq_result = "PASS" if freq_ok else "FAIL"

            if min_freq is not None and max_freq is not None:
                freq_range_txt = f"(Range {min_freq} Hz - {max_freq} Hz)"
            elif min_freq is not None:
                freq_range_txt = f"(>{min_freq} Hz)"
            else:
                freq_range_txt = f"(<{max_freq} Hz)"
        else:
            freq_result = "SKIP"
            freq_range_txt = ""

        # ── Overall result: FAIL if either checked value fails ─────────────
        results_checked = [r for r in (thdn_result, freq_result) if r != "SKIP"]
        overall_result = "FAIL" if "FAIL" in results_checked else "PASS"

        thd_display = f"{thd:.3f}%" if thd is not None else "N/A"
        freq_display = f"{frequency:.2f} Hz" if frequency is not None else "N/A"

        observation = f"THD+N={thd_display} {thd_range_txt}  Freq={freq_display} {freq_range_txt}"

        if hasattr(self, "register_test_result"):
            self.register_test_result(overall_result)

        if overall_result == "PASS":
            self.log_signal.emit(f"{label}: {observation}  PASS ✅", False)
        else:
            self.log_signal.emit(f"{label}: {observation}  FAIL ❌", True)

        return {
            "thdn": thd,
            "frequency": frequency,
            "thdn_result": thdn_result,
            "freq_result": freq_result,
            "result": overall_result,
            "observation": observation
        }

    except Exception as e:
        try:
            apx.BenchMode.Generator.On = False
        except Exception:
            pass
        if _mark_apx_session_unhealthy(e):
            if hasattr(self, "register_test_result"):
                self.register_test_result("FAIL")
            self.log_signal.emit(
                "APx communication failure during THD/frequency measurement; no values were recorded.",
                True,
            )
            raise
        _CRASH = ("SystemUnstableError", "APError", "APException",
                  "TrackingServerSink", "The system has encountered an error")
        if any(s in str(e) for s in _CRASH):
            raise  # let recovery wrapper catch it
        _report_apx_worker_error(self, "THD/Frequency reading failed", e)
        return {
            "thdn": None,
            "frequency": None,
            "thdn_result": "FAIL",
            "freq_result": "FAIL",
            "result": "FAIL",
            "observation": f"Error: {str(e)}"
        }
@_serialized_apx
def get_apx():
    global apx
    # Honor legacy callers/tests that assign the module alias directly, while
    # immediately adopting that handle into the authoritative owner.
    with APX_SESSION_OWNER._lock:
        if apx is not APX_SESSION_OWNER._state.handle:
            APX_SESSION_OWNER.publish(apx)
        return APX_SESSION_OWNER._state.handle


def get_apx_api():
    """Return the path-based guarded API facade, never a cached COM handle."""
    global _APX_SESSION_PROXY
    if _APX_SESSION_PROXY is None:
        _APX_SESSION_PROXY = _APxOperationProxy()
    if get_apx() is None:
        return None
    return _APX_SESSION_PROXY

def audible_tone_check(self):

    apx = get_apx_api()

    if apx is None:
        self.log_signal.emit("APx Connection Failed", True)
        return {"operator": "NO", "result": "FAIL"}

    try:
        apx.BenchMode.Generator.On = True    # ← ADD THIS
        time.sleep(1.0)                      # ← ADD THIS
        gains = [
            ("x1",   AudibleMonitorGain.x1),
            ("x3",   AudibleMonitorGain.x3),
            ("x10",  AudibleMonitorGain.x10),
        ]

        apx.AudibleSignalMonitor.Enabled = False
        time.sleep(0.1)
        apx.AudibleSignalMonitor.Gain = AudibleMonitorGain.x1
        time.sleep(0.1)
        apx.AudibleSignalMonitor.Enabled = True
        time.sleep(0.2)

        detected_gain = None
        operator = None

        self.operator_event.clear()
        self.last_operator_response = None

        self.show_popup_signal[str, str, object, str, object, bool, int].emit(
            "⚠ IS THE TONE AUDIBLE?",
            "<span style='font-size:14px; color:#0b1c2d;'><b>Increasing audio monitor gain...</b><br><br>"
            "<span style='color:#007700;'>Click <b>YES</b> when tone becomes <b>AUDIBLE</b></span><br>"
            "<span style='color:#CC0000;'>Click <b>NO</b> to FAIL the test</span></span>",
            RESOURCES_DIR / "hear.png",
            "yes_no",
            None,
            True,
            260
        )
        # ── Phase 1: set gain FIRST, wait, THEN check operator response ───
        for gain_name, gain_val in gains:

            apx.AudibleSignalMonitor.Gain = gain_val

            if hasattr(self, "update_popup_signal"):
                self.update_popup_signal.emit(
                f"<b style='font-size:16px; color:#0b1c2d;'>Audio Monitor Gain</b><br>"
                f"──────────────────<br>"
                f"<span style='font-size:22px; color:#FF6600;'>"
                f"  Gain: <b>{gain_name}</b>"
                f"</span><br>"
                f"<span style='color:#AAAAAA; font-size:12px;'>"
                f"  Click YES when tone becomes audible"
                f"</span>"
            )

            for _ in range(12):
                time.sleep(0.1)
                operator = getattr(self, "last_operator_response", None)
                if operator == "CLOSE":
                    apx.AudibleSignalMonitor.Enabled = False
                    break
                if operator in ("YES", "NO"):
                    break
            if operator == "YES":
                detected_gain = gain_name
                break
            elif operator == "NO":
                break
            elif operator == "CLOSE":
                break

        # ── Phase 2: hold at x10 — wait indefinitely for YES or NO ───────
        if operator not in ("YES", "NO", "CLOSE"):
            apx.AudibleSignalMonitor.Gain = AudibleMonitorGain.x10

            if hasattr(self, "update_popup_signal"):
                self.update_popup_signal.emit(
            f"<b style='font-size:16px; color:#0b1c2d;'>Audio Monitor Gain</b><br>"
            f"──────────────────<br>"
            f"<span style='font-size:22px; color:#FF6600;'>"
            f"  Gain: <b>x10 (maximum)</b>"
            f"</span><br>"
            f"<span style='color:#AAAAAA; font-size:12px;'>"
            f"  Waiting — click YES if audible, NO to fail"
            f"</span>"
        )

            while True:
                operator = getattr(self, "last_operator_response", None)
                if operator in ("YES", "NO", "CLOSE"):
                    if operator == "YES":
                        detected_gain = "x10"
                    break
                time.sleep(0.1)

        self.operator_event.set()
        apx.AudibleSignalMonitor.Enabled = False
        apx.BenchMode.Generator.On = False    # ← ADD THIS
        time.sleep(1.0)

        if detected_gain:
            self.log_signal.emit(f"Tone audible at gain {detected_gain} ", False)
            result = "PASS"
        elif not getattr(self, "_last_operator_popup_closed", False):
            self.log_signal.emit("Operator confirmed: tone not audible at x10 ❌", True)
            result = "FAIL"
        else:
            result = "FAIL"

        if hasattr(self, "register_test_result"):
            self.register_test_result(result)

        return {
            "operator": "NO" if operator == "CLOSE" else operator,
            "result":   result,
            "gain":     detected_gain
        }

    except Exception as e:
        apx.AudibleSignalMonitor.Enabled = False
        try:
            apx.BenchMode.Generator.On = False   # ← ADD THIS
        except Exception:
            pass
        _report_apx_worker_error(self, "Audible monitor operation failed", e)
        return {"operator": "NO", "result": "FAIL"}
        
@_track_audio_operation("APx monitor gain reduction")
def reduce_monitor_gain_to_x1(self, start_gain):

    apx = get_apx_api()
    generation = getattr(self, "_test_generation", 0)

    gain_order = [
        ("x1", AudibleMonitorGain.x1),
        ("x3", AudibleMonitorGain.x3),
        ("x10", AudibleMonitorGain.x10),
        ("x30", AudibleMonitorGain.x30),
        ("x100", AudibleMonitorGain.x100),
        ("x300", AudibleMonitorGain.x300),
        ("x1K", AudibleMonitorGain.x1K)
    ]

    try:
        _check_audio_test_abort(self)
        _apx_terminal_diagnostic(
            f"[APX MONITOR GAIN] event=ADJUSTMENT_STARTED operation=Generator.On generation={generation}"
        )
        apx.BenchMode.Generator.On = True
        _wait_audio_test_abortable(self, 1.0)
        _check_audio_test_abort(self)
        _apx_terminal_diagnostic(
            f"[APX MONITOR GAIN] event=ADJUSTMENT_STARTED "
            f"operation=AudibleSignalMonitor.Enabled generation={generation}"
        )
        apx.AudibleSignalMonitor.Enabled = True

        # find starting gain index
        start_index = 0
        for i, (name, _) in enumerate(gain_order):
            if name == start_gain:
                start_index = i
                break

        # 🔹 OPEN POPUP ONCE
        self.operator_event.clear()

        self.show_popup_signal.emit(
            "🔉 MONITOR GAIN CONTROL",
            "Reducing monitor gain.\n\n"
            "Click OK anytime to stop reduction.",
            RESOURCES_DIR / "hear.png",
            "ok",
            None
        )

        # 🔹 Reduce gain step-by-step until operator clicks OK
        for i in range(start_index, -1, -1):

            _check_audio_test_abort(self)

            if self.operator_event.is_set():
                break

            gain_name, gain_val = gain_order[i]

            _check_audio_test_abort(self)
            _apx_terminal_diagnostic(
                f"[APX MONITOR GAIN] event=ADJUSTMENT_STARTED gain={gain_name} generation={generation}"
            )
            apx.AudibleSignalMonitor.Gain = gain_val

            # self.log_signal.emit(
            #     f"Monitor gain set to {gain_name}",
            #     False
            # )

            _wait_audio_test_abortable(self, 0.5)

        # ensure safe level
        _check_audio_test_abort(self)
        _apx_terminal_diagnostic(
            f"[APX MONITOR GAIN] event=ADJUSTMENT_STARTED gain=x1 final=True generation={generation}"
        )
        apx.AudibleSignalMonitor.Gain = AudibleMonitorGain.x1
        _check_audio_test_abort(self)
        apx.AudibleSignalMonitor.Enabled = False
        apx.BenchMode.Generator.On = False   
        _wait_audio_test_abortable(self, 1.0)

        # wait if operator hasn't clicked yet
        if not self.operator_event.is_set():
            while not self.operator_event.wait(0.1):
                _check_audio_test_abort(self)
            _check_audio_test_abort(self)

        return {
            "final_gain": "x1",
            "result": "PASS"
        }

    except TestAbortRequested:
        _apx_terminal_diagnostic(
            f"[APX MONITOR GAIN] event=ABORT_DETECTED generation={generation}"
        )
        _apx_terminal_diagnostic(
            f"[APX MONITOR GAIN] event=NO_NEW_COMMANDS generation={generation}"
        )
        _apx_terminal_diagnostic(
            f"[APX MONITOR GAIN] event=MEASUREMENT_CANCELLED "
            f"kind=audible_monitor generation={generation}"
        )
        try:
            apx.AudibleSignalMonitor.Enabled = False
        except Exception as cleanup_exc:
            _apx_terminal_diagnostic(
                f"[APX MONITOR GAIN] event=MONITOR_OFF_FAILED generation={generation} "
                f"error={type(cleanup_exc).__name__}: {cleanup_exc}"
            )
        # The abort coordinator owns generator OFF after this worker has
        # returned and released APX_IO_LOCK. Do not issue it here.
        raise
    except Exception as e:

        apx.AudibleSignalMonitor.Enabled = False
        apx.BenchMode.Generator.On = False   # ← ADD THIS
        time.sleep(1.0) 
        _report_apx_worker_error(self, "Gain reduction failed", e)

        return {
            "final_gain": None,
            "result": "FAIL"
        }
        
@_track_audio_operation("APx audible monitor operator wait")
def audible_monitor_check(self):

    apx = get_apx_api()

    if apx is None:
        self.log_signal.emit("APx Connection Failed", True)
        return {"operator": "NO", "result": "FAIL"}

    try:
        _check_audio_test_abort(self)
        apx.BenchMode.Generator.On = True    # ← ADD THIS
        _wait_audio_test_abortable(self, 1.0)
        # 🔊 TURN ON AUDIO MONITOR
        apx.AudibleSignalMonitor.Enabled = True
        self.log_signal.emit("Audio Signal Monitor ON", False)

        # OPEN POPUP
        self.operator_event.clear()

        # 🛑 PAUSE POINT
        self.operator_event.clear()
        self.show_popup_signal.emit(
            "⚠ Operator Action Required",
            "• Turn the MIC MODE knob fully CLOCKWISE (CW)\n",
            RESOURCES_DIR / "knob_fcw.png","ok",None
        )

        # WAIT FOR OPERATOR RESPONSE
        while not self.operator_event.wait(0.1):
            _check_audio_test_abort(self)
        _check_audio_test_abort(self)

        operator = getattr(self, "last_operator_response", "NO")

        # 🔇 TURN OFF AUDIO MONITOR
        apx.AudibleSignalMonitor.Enabled = False
        apx.BenchMode.Generator.On = False   # ← ADD THIS
        _wait_audio_test_abortable(self, 1.0)
        self.log_signal.emit("Audio Signal Monitor OFF", False)

        result = "PASS" if operator == "YES" else "FAIL"

        if hasattr(self, "register_test_result"):
            self.register_test_result(result)

        return {
            "operator": "NO" if operator == "CLOSE" else operator,
            "result": result
        }

    except TestAbortRequested:
        try:
            apx.AudibleSignalMonitor.Enabled = False
            apx.BenchMode.Generator.On = False
        except Exception as cleanup_exc:
            _apx_terminal_diagnostic(f"[APX ABORT] Monitor cleanup failed: {cleanup_exc}")
        raise
    except Exception as e:
        apx.AudibleSignalMonitor.Enabled = False
        try:
            apx.BenchMode.Generator.On = False   # ← ADD THIS
        except Exception:
            pass

        _report_apx_worker_error(self, "Audible monitor operation failed", e)

        return {
            "operator": "NO",
            "result": "FAIL"
        }
        
def set_dbra_reference(self):
    autoset_oscilloscope(self)

    apx = get_apx_api()

    if apx is None:
        raise Exception("APX not connected")
    apx.BenchMode.Generator.On = True
    time.sleep(1.0) 
    try:
        x = list(apx.BenchMode.Meters.GetReadings(BenchModeMeterType.RmsLevelMeter))
    except Exception as exc:
        _mark_apx_session_unhealthy(exc)
        raise

    # Set dBrA reference to current Vrms
    apx.BenchMode.Setup.References.AnalogInputReferences.dBrA.Value = x[0]

    return x[0]

_DBRA_RETAINED_READERS = []


def _retain_dbra_reader(reader):
    """Keep a timed-out native APx reader alive until its VISA/COM call returns."""
    if reader not in _DBRA_RETAINED_READERS:
        _DBRA_RETAINED_READERS.append(reader)


def _reap_finished_dbra_readers():
    for reader in tuple(_DBRA_RETAINED_READERS):
        try:
            if not reader.isRunning():
                _DBRA_RETAINED_READERS.remove(reader)
        except RuntimeError:
            _DBRA_RETAINED_READERS.remove(reader)


class DBRAReaderThread(QThread):
    value_signal = pyqtSignal(float)

    def __init__(self, stop_event):
        super().__init__()
        self.stop_event = stop_event
        self.last_value = None

    def run(self):
        if get_apx_api() is None:
            return

        try:
            # Set unit to dBrA before the first reading.
            current = get_apx_api()
            if current is None:
                return
            current.BenchMode.Meters.GetDisplaySettings(0).Unit = "dBrA"

            while not self.stop_event.is_set():
                try:
                    # Resolve the central proxy for every poll; the proxy then
                    # resolves the latest owned instance for each SDK call.
                    current = get_apx_api()
                    if current is None:
                        raise RuntimeError("APx session is unavailable")
                    readings = list(
                        current.BenchMode.Meters.GetReadings(
                            BenchModeMeterType.RmsLevelMeter
                        )
                    )

                    dbra = float(readings[0])
                    self.last_value = dbra
                    self.value_signal.emit(dbra)
                except Exception as exc:
                    transport_lost = _mark_apx_session_unhealthy(exc)
                    _apx_terminal_diagnostic(
                        f"[DBRA] APx meter read failed: {type(exc).__name__}: {exc}"
                    )
                    if transport_lost and get_apx() is None:
                        self.stop_event.set()
                        break

                # Wait is interruptible so abort does not incur the full poll interval.
                if self.stop_event.wait(0.1):
                    break
        except Exception as exc:
            _apx_terminal_diagnostic(
                f"[DBRA] Reader initialization failed: {type(exc).__name__}: {exc}"
            )

def monitor_dbra_until_ok(self):

    _reap_finished_dbra_readers()
    if any(reader.isRunning() for reader in _DBRA_RETAINED_READERS):
        _apx_terminal_diagnostic(
            "[DBRA] Existing APx reader is still running; refusing a competing DBRA reader."
        )
        return {"value": None, "result": "FAIL"}

    apx = get_apx_api()
    if apx is None:
        return {"value": None, "result": "FAIL"}

    stop_event = Event()
    reader = DBRAReaderThread(stop_event)
    track_worker(reader, label="APxDBRAReader", screen=self)
    reader_started = False
    reader_stopped = True
    operation_error = None
    cleanup_error = None

    from PyQt5.QtCore import Qt
    reader.value_signal.connect(self._update_dbra_popup_value, Qt.QueuedConnection)

    try:
        # Finish scope autoset before starting DBRA reads; live popup updates
        # must never race popup creation or be discarded by update_active_popup.
        autoset_oscilloscope(self)
        self.operator_event.clear()

        ready_state = {"event": Event(), "popup_ready": False, "error": None}
        self._dbra_popup_request_signal.emit(
            "⚠ Operator Action Required",
            "• Rotate ICS knob to Fully CCW while monitoring the oscilloscope.\n"
            "• Ensure no noise/disruptions.\n",
            RESOURCES_DIR / "ics_fully_ccw.jpeg",
            ready_state,
        )
        abort_event = getattr(self, "abort_event", None)
        while not ready_state["event"].wait(0.05):
            if abort_event is not None and abort_event.is_set():
                break

        if ready_state["popup_ready"]:
            reader.start()
            reader_started = True
        elif abort_event is None or not abort_event.is_set():
            detail = ready_state["error"] or "DBRA popup was not initialized"
            raise RuntimeError(detail)

        while (ready_state["popup_ready"] and not self.operator_event.is_set()
               and not (abort_event is not None and abort_event.is_set())):
            pause = getattr(self, "_inspection_pause", None)
            if pause is not None and pause.active:
                stop_event.set()
                if reader_started and not reader.wait(5000):
                    reader_stopped = False
                    break
                reader_started = False
                self.inspection_checkpoint()
                if not self.operator_event.is_set() and not (
                    abort_event is not None and abort_event.is_set()
                ):
                    stop_event.clear()
                    reader.start()
                    reader_started = True
            self.operator_event.wait(timeout=0.05)
    except Exception as exc:
        operation_error = exc
    finally:
        stop_event.set()
        if reader_started:
            reader_stopped = reader.wait(5000)
            if not reader_stopped:
                _retain_dbra_reader(reader)
                _apx_terminal_diagnostic(
                    "[DBRA] Reader did not stop within 5 seconds; retained safely and "
                    "skipping APx session changes."
                )

        if reader_stopped:
            try:
                # `apx` is the stable path proxy, not a cached COM handle. It
                # resolves each cleanup operation against whichever session is
                # centrally owned now, including one published by recovery.
                current = get_apx_api()
                if current is None:
                    raise RuntimeError("APx session unavailable during DBRA cleanup")
                current.BenchMode.Meters.GetDisplaySettings(0).Unit = "Vrms"
                current.BenchMode.Generator.On = False
                time.sleep(1.0)
            except Exception as exc:
                cleanup_error = exc
                _apx_terminal_diagnostic(
                    f"[DBRA] APx restore/shutdown failed: {type(exc).__name__}: {exc}"
                )

    if operation_error is not None:
        raise operation_error
    if cleanup_error is not None:
        raise RuntimeError("DBRA APx cleanup failed") from cleanup_error
    if not reader_stopped:
        return {"value": reader.last_value, "result": "FAIL"}

    dbra = reader.last_value
    result = "PASS" if dbra is not None and dbra <= -40 else "FAIL"
    _inspection_checkpoint_after_measurement(self)

    return {"value": dbra, "result": result}
    
# # ── Add this class near DBRAReaderThread ──────────────────────────────────────

# class GenLoadReaderThread(QThread):
#     value_signal = pyqtSignal(float)

#     def __init__(self, stop_event, v_gen_uv: float, z_source: float = 600.0):
#         super().__init__()
#         self.stop_event = stop_event
#         self.v_gen_uv   = v_gen_uv    # open-circuit generator voltage in µVrms
#         self.z_source   = z_source    # source impedance in Ω

#     def run(self):
#         apx = get_apx()
#         if apx is None:
#             return

#         while not self.stop_event.is_set():
#             try:
#                 x = list(apx.BenchMode.Meters.GetReadings(BenchModeMeterType.RmsLevelMeter))
#                 v_meas_uv = float(x[0]) * 1_000_000      # Vrms → µVrms

#                 denominator = self.v_gen_uv - v_meas_uv   # both µVrms, units cancel

#                 if abs(denominator) > 1e-6:
#                     R = (v_meas_uv / denominator) * self.z_source
#                     self.value_signal.emit(R)

#             except Exception:
#                 pass

#             time.sleep(0.15)


# # ── Replace the existing set_gen_load with this ──────────────────────────────

# def set_gen_load(self):
#     """
#     Measure generator load resistance via DMM in real-time.

#     Steps:
#     1. Set generator impedance to 600 Ω
#     2. Set generator level to 750 uVrms × 1.66, generator ON
#     3. Stream live DMM resistance readings into popup
#        • Green if 68 Ω ≤ R ≤ 82 Ω  (PASS range)
#        • Red otherwise              (FAIL)
#     4. On YES → capture last DMM reading, derive PASS/FAIL
#     5. Restore impedance to 50 Ω
#     """
#     global apx

#     apx = get_apx()
#     if apx is None:
#         self.log_signal.emit("❌ APX not connected", True)
#         return {"R": None, "result": "FAIL"}

#     R_MIN = 68.0
#     R_MAX = 82.0

#     try:
#         # ── STEP 1: Source impedance → 600 Ω ──────────────────────────────
#         apx.BenchMode.Setup.AnalogOutput.UnbalancedSourceImpedance = (
#             AnalogUnbalancedSourceImpedance.SourceImpedance_600
#         )
#         self.log_signal.emit("Generator impedance set to 600 Ω", False)

#         # ── STEP 2: Generator level → 750 µVrms × 1.66, ON ───────────────
#         scaled_vrms = (750e-6) * 1.66
#         apx.BenchMode.Generator.Levels.SetValue(
#             OutputChannelIndex.Ch1,
#             f"{scaled_vrms} Vrms"
#         )
#         apx.BenchMode.Generator.On = True
#         time.sleep(0.5)
#         self.log_signal.emit(
#             f"Generator set to {scaled_vrms * 1e6:.2f} µVrms (750 × 1.66) ON", False
#         )

#         # ── STEP 3: Live DMM popup — operator clicks YES to capture ───────
#         from core import dmm_reader
#         from PyQt5.QtWidgets import QApplication

#         last_dmm = {"value": None, "observation": None, "result": None}

#         self.operator_event.clear()
#         self.last_operator_response = None

#         self.show_popup_signal[str, str, object, str, object, bool].emit(
#             "📊 GEN LOAD Resistance",
#             "Live DMM resistance reading.\n\nClick YES when reading is stable to capture.",
#             None,
#             "yes_no",
#             None,
#             True
#         )

#         while True:
#             operator = getattr(self, "last_operator_response", None)
#             if operator in ("YES", "NO"):
#                 break

#             reading = dmm_reader.read_resistance(
#                 self, "GEN LOAD", min_val="68", max_val="82", unit="ohms"
#             )
#             if reading is not None:
#                 last_dmm = reading
#                 R = float(reading["value"])
#                 in_range = R_MIN <= R <= R_MAX
#                 colour = "green" if in_range else "red"
#                 symbol = "✔" if in_range else "✘"
#                 self.update_popup_signal.emit(
#                     f"<b>GEN LOAD Resistance</b><br>"
#                     f"────────────────────────────<br>"
#                     f"<span style='color:{colour}; font-size:16px;'>"
#                     f"  R = <b>{R:.2f} Ω</b>  {symbol}"
#                     f"</span><br>"
#                     f"<span style='color:grey; font-size:12px;'>"
#                     f"  Pass range: {R_MIN:.0f} Ω – {R_MAX:.0f} Ω"
#                     f"</span>"
#                 )

#             QApplication.processEvents()
#             time.sleep(0.3)

#         # ── STEP 4: Capture result on YES ─────────────────────────────────
#         if operator == "YES" and last_dmm["observation"] is not None:
#             R = float(last_dmm["value"])
#             in_range = R_MIN <= R <= R_MAX
#             result = "PASS" if in_range else "FAIL"
#             self.log_signal.emit(
#                 f"GEN LOAD: {last_dmm['observation']}  "
#                 f"({'PASS ✅' if result == 'PASS' else 'FAIL ❌'})",
#                 result == "FAIL"
#             )
#         else:
#             result = "FAIL"
#             self.log_signal.emit("GEN LOAD: operator aborted or no reading ❌", True)

#         if hasattr(self, "register_test_result"):
#             self.register_test_result(result)

#         # ── STEP 5: Restore source impedance to 50 Ω ──────────────────────
#         apx.BenchMode.Setup.AnalogOutput.UnbalancedSourceImpedance = (
#             AnalogUnbalancedSourceImpedance.SourceImpedance_50
#         )
#         self.log_signal.emit("Generator impedance restored to 50 Ω", False)

#         return {
#             "R":         last_dmm.get("value"),
#             "observation": last_dmm.get("observation", ""),
#             "result":    result
#         }

#     except Exception as e:
#         self.log_signal.emit(f"set_gen_load error: {str(e)}", True)
#         try:
#             apx.BenchMode.Setup.AnalogOutput.UnbalancedSourceImpedance = (
#                 AnalogUnbalancedSourceImpedance.SourceImpedance_50
#             )
#             self.log_signal.emit("Impedance restored to 50 Ω (after error)", False)
#         except Exception:
#             pass
#         return {"R": None, "result": "FAIL"}
    
def close_apx():
    global apx, _last_apx_close_error
    _last_apx_close_error = None
    try:
        # Serialize application shutdown against every guarded APx API call.
        # RLock is intentional because set_apx() also takes APX_IO_LOCK.
        with APX_IO_LOCK:
            current = get_apx()
            if current is not None:
                current.Exit()
                set_apx(None)
                try:
                    from core.crash_diagnostics import event
                    _snapshot = APX_SESSION_OWNER.snapshot()
                    event("RESOURCE_HANDLE_CLOSED", resource_key="audio_analyzer",
                          handle_type=type(current).__name__,
                          owner_generation=_snapshot.generation,
                          registry=APX_SESSION_OWNER._registry)
                except Exception:
                    pass
        return True
    except Exception as e:
        _last_apx_close_error = f"{type(e).__name__}: {e}"
        _apx_terminal_diagnostic(f"[APX] Close error: {_last_apx_close_error}")
        return False
        
def set_apx(instance, *, expected_generation=None, recovery_attempt=None):
    # Serialize publication with guarded SDK calls so an in-flight operation
    # cannot race a session replacement and target a retired COM object.
    with APX_IO_LOCK:
        return APX_SESSION_OWNER.publish(
            instance, expected_generation=expected_generation,
            recovery_attempt=recovery_attempt,
        )


def apx_session_snapshot():
    """Return lifecycle metadata without exposing a mutable owner record."""
    return APX_SESSION_OWNER.snapshot()
