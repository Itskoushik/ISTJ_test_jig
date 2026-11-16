"""Authoritative, thread-safe references for Device Monitor instrument sessions.

The registry records ownership and identity; it deliberately never opens or
closes hardware sessions. Existing device-specific lifecycle code remains the
only place allowed to acquire or retire a handle.
"""

from dataclasses import dataclass, replace
from threading import RLock
from typing import Any


@dataclass(frozen=True)
class InstrumentSession:
    key: str
    handle: Any = None
    resource_name: str | None = None
    identity: str | None = None
    connected: bool = False
    generation: int = 0
    resource_manager: Any = None
    resource_manager_owner: str | None = None
    io_lock: Any = None
    last_error: str | None = None


class InstrumentRegistry:
    """Stores the currently published session for each monitored instrument."""

    KEYS = ("psu", "dmm", "oscilloscope", "audio_analyzer", "istj")

    def __init__(self):
        self._lock = RLock()
        self._sessions = {key: InstrumentSession(key=key) for key in self.KEYS}

    def get(self, key: str) -> InstrumentSession:
        key = self._normalize_key(key)
        with self._lock:
            return self._sessions[key]

    def snapshot(self) -> dict[str, InstrumentSession]:
        with self._lock:
            return dict(self._sessions)

    def advance_generation(self, key: str) -> InstrumentSession:
        """Invalidate in-flight compare-and-swap publishers without changing ownership."""
        key = self._normalize_key(key)
        with self._lock:
            current = self._sessions[key]
            updated = replace(current, generation=current.generation + 1)
            self._sessions[key] = updated
            try:
                from core.crash_diagnostics import event
                event("RESOURCE_GENERATION_ADVANCED", registry=self, resource_key=key,
                      previous_generation=current.generation,
                      resource_generation=updated.generation,
                      connected=updated.connected)
            except Exception:
                pass
            return updated

    def publish(
        self,
        key: str,
        handle: Any,
        *,
        resource_name: str | None = None,
        identity: str | None = None,
        resource_manager: Any = None,
        resource_manager_owner: str | None = None,
        io_lock: Any = None,
        expected_generation: int | None = None,
    ) -> InstrumentSession | None:
        """Publish a validated handle; return None if a newer session won."""
        key = self._normalize_key(key)
        with self._lock:
            current = self._sessions[key]
            if (expected_generation is not None
                    and current.generation != expected_generation):
                return None
            resolved_resource = resource_name or getattr(handle, "resource_name", None)
            resolved_rm = (resource_manager if resource_manager is not None
                           else current.resource_manager)
            resolved_owner = resource_manager_owner or current.resource_manager_owner
            resolved_lock = io_lock if io_lock is not None else current.io_lock
            if (current.handle is handle and current.connected == (handle is not None)
                    and current.resource_name == resolved_resource
                    and current.identity == identity
                    and current.resource_manager is resolved_rm
                    and current.resource_manager_owner == resolved_owner
                    and current.io_lock is resolved_lock):
                return current
            session = InstrumentSession(
                key=key,
                handle=handle,
                resource_name=resolved_resource,
                identity=identity,
                connected=handle is not None,
                generation=current.generation + 1,
                resource_manager=resolved_rm,
                resource_manager_owner=resolved_owner,
                io_lock=resolved_lock,
            )
            self._sessions[key] = session
            try:
                from core.crash_diagnostics import event
                event("RESOURCE_REPLACED" if current.handle is not None else "RESOURCE_PUBLISHED",
                      registry=self, resource_key=key, resource_generation=session.generation,
                      connected=session.connected,
                      handle_type=type(handle).__name__ if handle is not None else None,
                      previous_handle_id=(hex(id(current.handle)) if current.handle is not None else None),
                      handle_id=(hex(id(handle)) if handle is not None else None),
                      handle_changed=current.handle is not handle,
                      resource_name=session.resource_name,
                      resource_manager_changed=current.resource_manager is not resolved_rm,
                      identity_changed=current.identity != identity,
                      owner_changed=current.resource_manager_owner != resolved_owner)
            except Exception:
                pass
            return session

    def mark_disconnected(
        self,
        key: str,
        error: str | None = None,
        *,
        expected_generation: int | None = None,
        clear_handle: bool = False,
        clear_resource_manager: bool = False,
        source: str | None = None,
    ) -> InstrumentSession | None:
        key = self._normalize_key(key)
        with self._lock:
            current = self._sessions[key]
            if (expected_generation is not None
                    and current.generation != expected_generation):
                return None
            updated = replace(
                current,
                handle=None if clear_handle else current.handle,
                resource_manager=None if clear_resource_manager else current.resource_manager,
                resource_manager_owner=None if clear_resource_manager else current.resource_manager_owner,
                connected=False,
                generation=current.generation + 1,
                last_error=error,
            )
            self._sessions[key] = updated
            try:
                from core.crash_diagnostics import event
                event("RESOURCE_INVALIDATED", registry=self, resource_key=key,
                      source=source, error=error,
                      previous_generation=current.generation,
                      resource_generation=updated.generation, connected=False,
                      handle_cleared=clear_handle, resource_manager_cleared=clear_resource_manager)
            except Exception:
                pass
            return updated

    def _normalize_key(self, key: str) -> str:
        key = key.lower().replace("-", "_").replace(" ", "_")
        aliases = {"scope": "oscilloscope", "audio": "audio_analyzer",
                   "mcu": "istj", "microcontroller": "istj"}
        key = aliases.get(key, key)
        if key not in self._sessions:
            raise KeyError(f"Unknown instrument registry key: {key}")
        return key
