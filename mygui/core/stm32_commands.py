import time
import serial
import serial.tools.list_ports
import threading
from core.terminal_logging import safe_print as print
from core.test_abort import TestAbortRequested
# AFTER
class RelayStateTracker:
    """
    Tracks the last commanded state of every relay — binary (on/off) AND
    multi-state (S23 local/remote, S28/S31 8ohm/neutral/600ohm) — so it
    can be restored after a PSU reconnect + default-state reset.

    Keyed by relay group name (e.g. "s31", "j13"), not by the exact
    command name, so switching a multi-state relay between two non-default
    states overwrites the same slot instead of leaving stale duplicates.
    """
    _relay_states: dict = {}    # group_name -> (fname, cmd_func)  (last commanded non-default state)
    _order: list = []           # group_name, in first-seen order
    _lock = __import__("threading").Lock()

    # Suffixes that represent a relay's DEFAULT state (i.e. what
    # set_default_states() already puts it in) — no need to replay these.
    _DEFAULT_SUFFIXES = ("_off", "_neutral", "_local")
    # All recognized state suffixes, used only to derive the group name.
    _STATE_SUFFIXES = ("_on", "_off", "_local", "_remote",
                        "_8ohm", "_8ohms", "_neutral", "_600ohm", "_600ohms")

    @classmethod
    def _group_name(cls, fname: str) -> str:
        """set_j13_on -> j13, set_s31_600ohm -> s31, set_s23_remote -> s23"""
        base = fname[len("set_"):] if fname.startswith("set_") else fname
        for suffix in cls._STATE_SUFFIXES:
            if base.endswith(suffix):
                return base[: -len(suffix)]
        return base

    @classmethod
    def record_state(cls, fname: str, cmd_func):
        group = cls._group_name(fname)
        with cls._lock:
            if fname.endswith(cls._DEFAULT_SUFFIXES):
                # Relay is back at its default state — set_default_states()
                # already covers this, nothing to replay.
                cls._relay_states.pop(group, None)
                if group in cls._order:
                    cls._order.remove(group)
                return
            cls._relay_states[group] = (fname, cmd_func)
            if group not in cls._order:
                cls._order.append(group)

    @classmethod
    def clear(cls):
        with cls._lock:
            cls._relay_states.clear()
            cls._order.clear()

    # Names of relay groups that failed on the most recent restore_all()
    # call — callers (e.g. the screen's log line) can read this to tell
    # the operator exactly what to check instead of a generic warning.
    last_restore_failures: list = []

    @classmethod
    def restore_all(cls, screen=None, delay: float = 0.2) -> bool:
        def _log(msg, err=False):
            if screen is not None:
                screen.log_signal.emit(msg, err)
            else:
                print(f"[RELAY RESTORE] {msg}")

        cls.last_restore_failures = []

        with cls._lock:
            snapshot = [(group, *cls._relay_states[group]) for group in cls._order]

        expected = len(snapshot)
        if expected == 0:
            _log("No saved relay state to restore.", False)
            return True

        if STM32RelayController._cached_port is None:
            _log("No cached ISTJ CONTROLLER port yet — rescanning…", False)
            port_found = False
            for _ in range(5):
                if STM32RelayController.sync():
                    port_found = True
                    break
                time.sleep(1.0)
            if not port_found:
                _log("ISTJ CONTROLLER not found after rescanning — restore aborted.", True)
                cls.last_restore_failures = ["ALL (ISTJ CONTROLLER not found)"]
                return False

        default_ok = STM32RelayController.send_with_retry(STM32RelayController.set_default_states)
        if not default_ok:
            _log("Default-state sweep failed — retrying once…", True)
            time.sleep(0.5)
            default_ok = STM32RelayController.send_with_retry(STM32RelayController.set_default_states)
        if not default_ok:
            _log("Default-state sweep failed after retry — restore aborted.", True)
            cls.last_restore_failures = ["ALL (default-state sweep failed)"]
            return False

        time.sleep(0.5)
        print(f"[RELAY RESTORE] Relay snapshot contains {expected} active relay state(s).")

        def _run_pass(items, pass_label):
            still_failed = []
            for i, (group, fname, cmd_func) in enumerate(items, 1):
                ok = STM32RelayController.send_with_retry(cmd_func)
                state_desc = fname.replace("set_", "").replace(f"{group}_", "").upper()
                if ok:
                    print(f"[RELAY RESTORE] [{i}/{len(items)}] Restoring {group.upper()} → {state_desc}")
                else:
                    print(f"[RELAY RESTORE] [{i}/{len(items)}]{pass_label} Failed to restore {group.upper()} → {state_desc}")
                    still_failed.append((group, fname, cmd_func))
                time.sleep(delay)
            return still_failed

        remaining = _run_pass(snapshot, "")
        if remaining:
            _log(f"Retrying {len(remaining)} relay(s) that didn't restore…", False)
            time.sleep(0.5)
            remaining = _run_pass(remaining, " (retry)")

        cls.last_restore_failures = [group for group, _, _ in remaining]
        restored = expected - len(remaining)

        if cls.last_restore_failures:
            _log(
                f"Relay restoration incomplete: {restored}/{expected}. "
                f"Failed: {', '.join(g.upper() for g in cls.last_restore_failures)}",
                True,
            )
            return False

        _log(f"✅ Relay restoration verified: {restored}/{expected}.", False)
        return True


    
class STM32RelayController:
    """
    Handles ISTJ CONTROLLER relay commands (S23, S31, Jxx, etc.)
    Uses CRC-8 (poly 0x07) – SAME logic as disconnect handshake
    """

    BAUDRATE = 115200
    TIMEOUT = 2
    RECEIVE_DEADLINE = 0.5             # extra time to assemble a full 8-byte frame
    ISTJ_READINESS_TIMEOUT = 4.0
    ISTJ_READINESS_POLL_INTERVAL = 0.15
    MAX_DEFAULT_RESET_RECONNECT_RETRIES = 2
    _bus_lock = threading.Lock()       # serializes ALL ISTJ CONTROLLER serial transactions
    _recovery_lock = threading.Lock()  # serializes complete discover/poll/SYNC lifecycles

    # ── Cached last-known-good ISTJ CONTROLLER port, so routine sends skip the full
    # OS device enumeration (serial.tools.list_ports.comports()) on every
    # single relay command. Only re-scanned when the cached port fails.
    _cached_port = None
    _last_sync_error = ""
    # Set by sync() on its most recent attempt: True only when the port
    # replied with zero bytes (not garbage, not "port not found"). That
    # specific signature means the controller is alive and already synced,
    # it just didn't re-ACK this probe — wait_until_ready() uses this to
    # skip straight to relay restore instead of retrying sync() in a loop.
    _last_sync_rx_empty = False

    # ── Persistent connection used ONLY by set_default_states(), reused
    # across every sweep for the entire app session. Opened once, never
    # closed just because a sweep finished — that open/close per call was
    # the source of the USB sound on every default-state reset. Only torn
    # down if a real I/O exception proves the port is dead (5 consecutive
    # relay failures, or an unexpected exception mid-sweep).
    _default_state_conn = None
    _last_default_state_error = ""
    # Shared DeviceMonitor registry entry is the cross-device authority;
    # these class fields remain compatibility mirrors for existing callers.
    _session_registry = None

    # ── Relay-failure escalation state (Problems 1 & 4) ──
    _active_screen = None
    _relay_error_active = False

    # ── Optional progress hook for set_default_states() (drives the
    # "Switch Relays to Default" popup). Plain-Python callable so this
    # module stays Qt-free: cb(event, *args) with events
    #   "start"(total) "relay_start"(done, total, name)
    #   "relay_done"(done, total, name, ok) "end"(failed_names) "abort"()
    _default_progress_cb = None

    @classmethod
    def register_default_progress_callback(cls, cb):
        cls._default_progress_cb = cb

    @classmethod
    def _emit_default_progress(cls, event, *args):
        cb = cls._default_progress_cb
        if cb is None:
            return
        try:
            cb(event, *args)
        except Exception as e:      # UI problems must NEVER break the relay sweep
            print(f"[DEFAULT STATE] progress callback error ({event}): {e}")

    @classmethod
    def _log_default_state_diagnostic(cls, message: str, error=True):
        print(f"[DEFAULT STATE] {message}")
        screen = cls._active_screen
        signal = getattr(screen, "log_signal", None) if screen is not None else None
        if signal is not None:
            try:
                signal.emit(f"[RELAY RESET] {message}", error)
            except Exception:
                pass

    @classmethod
    def register_screen(cls, screen):
        cls._active_screen = screen

    @classmethod
    def register_session_registry(cls, registry):
        """Attach the application's shared instrument-session registry."""
        cls._session_registry = registry

    @classmethod
    def _publish_connection_locked(cls, handle, port, expected_generation=None):
        """Publish a validated serial handle, then update legacy mirrors.

        Caller must hold ``_bus_lock`` so relay I/O cannot observe mixed
        session generations while the registry and compatibility fields are
        brought into agreement.
        """
        if handle is None or not getattr(handle, "is_open", False):
            return False
        if not port or getattr(handle, "port", None) != port:
            return False
        registry = cls._session_registry
        if registry is not None:
            try:
                session = registry.publish(
                    "istj", handle, resource_name=port,
                    identity="ISTJ/STM32 serial",
                    resource_manager_owner="pyserial",
                    expected_generation=expected_generation,
                )
            except Exception as exc:
                cls._last_default_state_error = (
                    f"Could not publish ISTJ session: {type(exc).__name__}: {exc}"
                )
                return False
            if session is None or not session.connected or session.handle is not handle:
                cls._last_default_state_error = "A newer ISTJ session won publication."
                return False
        cls._default_state_conn = handle
        cls._cached_port = port
        return True

    @classmethod
    def _invalidate_connection_locked(cls, error=None, *, close=False):
        """Retire the central ISTJ reference and its legacy mirrors."""
        handle = cls._default_state_conn
        close_error = None
        if close and handle is not None:
            try:
                handle.close()
            except Exception as exc:
                close_error = exc
            try:
                from core.crash_diagnostics import event
                event("RESOURCE_HANDLE_CLOSE_FAILED" if close_error else "RESOURCE_HANDLE_CLOSED",
                      resource_key="istj", handle_type=type(handle).__name__,
                      error_type=type(close_error).__name__ if close_error else None,
                      registry=cls._session_registry)
            except Exception:
                pass
        cls._default_state_conn = None
        cls._cached_port = None
        registry = cls._session_registry
        if registry is not None:
            try:
                current = registry.get("istj")
                # Do not let retirement of an older handle invalidate a
                # newer session published by another lifecycle path.
                if current.handle is handle:
                    registry.mark_disconnected(
                        "istj", error or (str(close_error) if close_error else None),
                        expected_generation=current.generation, clear_handle=True,
                    )
            except Exception:
                pass
        if close_error is not None:
            cls._last_default_state_error = (
                f"Could not close ISTJ serial handle: {type(close_error).__name__}: {close_error}"
            )
            return False
        return True

    @classmethod
    def _load_connection_from_registry_locked(cls):
        """Mirror the central ISTJ session into compatibility fields."""
        registry = cls._session_registry
        if registry is None:
            return cls._default_state_conn, cls._cached_port
        try:
            session = registry.get("istj")
        except Exception:
            return cls._default_state_conn, cls._cached_port
        handle = session.handle if session.connected else None
        port = session.resource_name if handle is not None else None
        if (handle is not None and getattr(handle, "is_open", False)
                and getattr(handle, "port", None) == port):
            cls._default_state_conn = handle
            cls._cached_port = port
            return handle, port
        # A registry disconnect or dead central handle makes old mirrors
        # untrusted; callers must discover through prepare_and_sync().
        if session.connected:
            try:
                registry.mark_disconnected(
                    "istj", "Published ISTJ serial handle is no longer usable.",
                    expected_generation=session.generation, clear_handle=True,
                )
            except Exception:
                pass
        cls._default_state_conn = None
        cls._cached_port = None
        return None, None

    @classmethod
    def publish_validated_connection(cls, handle, port=None, expected_generation=None):
        """Public synchronized publication hook for validated ISTJ handles."""
        port = port or getattr(handle, "port", None)
        with cls._bus_lock:
            return cls._publish_connection_locked(handle, port, expected_generation)

    @classmethod
    def close_published_connection(cls, error="ISTJ connection closed"):
        """Close and invalidate the centrally published ISTJ handle safely."""
        with cls._bus_lock:
            cls._load_connection_from_registry_locked()
            return cls._invalidate_connection_locked(error, close=True)

    @classmethod
    def reset_relay_error_state(cls):
        cls._relay_error_active = False

    @classmethod
    def reset_bus_lock_if_stuck(cls):
        """
        A forcefully terminated worker thread may have been killed while
        holding cls._bus_lock (e.g. mid relay-off sweep in set_default_states).
        threading.Lock can't be force-released from outside the thread that
        holds it, so if it's still locked after that thread is confirmed
        dead, swap in a fresh one instead of letting every future relay
        command hang forever. Only call this AFTER thread.wait() confirms
        the owning thread has actually stopped.
        """
        try:
            if cls._bus_lock.locked():
                print("[RELAY] _bus_lock appeared stuck after forced stop — resetting it.")
                cls._bus_lock = threading.Lock()
                # Any serial handle the old holder had is untrusted now.
                cls._invalidate_connection_locked("ISTJ relay communication failed.")
        except Exception:
            pass

    @classmethod
    def _rediscover_for_default_reset_retry(cls, screen=None) -> bool:
        """Discard stale relay state, then discover and synchronize a fresh handle."""
        abort_event = getattr(screen, "abort_event", None) if screen is not None else None
        if abort_event is not None and abort_event.is_set():
            cls._last_default_state_error = "Relay reset recovery cancelled by abort."
            return False
        cls._last_default_state_error = ""

        # Never let prepare_and_sync reuse a handle from the failed sweep,
        # including a handle whose is_open flag stayed True after USB loss.
        with cls._bus_lock:
            cls._load_connection_from_registry_locked()
            stale = cls._default_state_conn
            if stale is not None:
                try:
                    stale.close()
                except Exception as exc:
                    cls._last_default_state_error = (
                        f"Could not release stale ISTJ handle before rediscovery: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    return False
            cls._invalidate_connection_locked(
                "Stale ISTJ connection discarded for relay reset retry."
            )

        try:
            readiness = cls.prepare_and_sync(
                max_attempts=3,
                delay=0.5,
                screen=screen,
                abort_event=abort_event,
                return_metadata=True,
            )
        except Exception as exc:
            cls._last_default_state_error = (
                f"ISTJ rediscovery/synchronization failed: {type(exc).__name__}: {exc}"
            )
            return False

        if isinstance(readiness, dict):
            status = readiness.get("status")
        else:
            status = readiness

        if status in ("SYNC_CONFIRMED", "ALREADY_SYNCED"):
            # Both statuses mean synchronization is ready. Require the
            # established open handle for the discovered port, but do not
            # add another protocol exchange after ALREADY_SYNCED.
            conn = cls._default_state_conn
            reported_port = readiness.get("port") if isinstance(readiness, dict) else None
            port = reported_port or cls._cached_port or getattr(conn, "port", None)
            if (conn is None or not getattr(conn, "is_open", False)
                    or not port or getattr(conn, "port", None) != port):
                cls._last_default_state_error = (
                    f"ISTJ reported {status}, but no open connection was published "
                    "for the discovered COM port."
                )
                return False

            with cls._bus_lock:
                if not cls._publish_connection_locked(conn, port):
                    return False
            cls._last_default_state_error = ""
            return True

        detail = ""
        if isinstance(readiness, dict):
            detail = readiness.get("error") or ""
        cls._last_default_state_error = (
            f"ISTJ controller could not be rediscovered and validated: "
            f"{status or 'no readiness status'}{': ' + detail if detail else ''}"
        )
        return False

    @classmethod
    def _recover_default_reset_after_retry(
        cls, failed_names, recovery_attempt: int, reset_label="Relay",
    ):
        """Retry rediscovery with the existing operator popup and bounded attempts."""
        screen = cls._active_screen
        attempts_used = recovery_attempt + 1  # this Retry selection starts one attempt
        while True:
            if cls._rediscover_for_default_reset_retry(screen):
                return attempts_used

            cls._emit_default_progress("pause")
            cls._log_default_state_diagnostic(
                f"{reset_label} reset retry could not re-establish ISTJ communication: "
                f"{cls._last_default_state_error}"
            )
            choice = cls._prompt_relay_reset_retry_or_abort(failed_names)
            if choice != "retry":
                cls._emit_default_progress("abort")
                if screen is not None:
                    try:
                        screen.abort_test_internal(reset_relays=False)
                    except Exception as exc:
                        print(f"[DEFAULT STATE] abort_test_internal() failed: {exc}")
                raise Exception("TEST_ABORTED_BY_USER")

            if attempts_used >= cls.MAX_DEFAULT_RESET_RECONNECT_RETRIES:
                cls._last_default_state_error = (
                    f"{reset_label} reset recovery attempts exhausted after "
                    f"{attempts_used} rediscovery attempt(s)."
                )
                if screen is not None and getattr(screen, "abort_event", None) is not None:
                    screen.abort_event.set()
                return None
            attempts_used += 1

    @classmethod
    def wait_until_ready(cls, max_attempts: int = 10, delay: float = 1.0, screen=None) -> str:
        """
        Establish a usable ISTJ CONTROLLER communication path after PSU reconnect.
        Never raises. Returns one of:
            "SYNC_CONFIRMED"        — sync() validated normally
            "ALREADY_SYNCED"        — sync() didn't validate but the cached port
                                    still answers a lightweight version probe
            "CONTROLLER_UNAVAILABLE" — nothing worked after max_attempts
        Only the final exhaustion is logged red; intermediate misses are informational.
        """
        def _log(msg, err=False):
            if screen is not None:
                screen.log_signal.emit(msg, err)
            else:
                print(f"[ISTJ READY] {msg}")

        for attempt in range(1, max_attempts + 1):
            if cls.sync():
                _log("✅ ISTJ CONTROLLER sync confirmed after PSU restore", False)
                return "SYNC_CONFIRMED"

            # A zero-byte reply on a port just validated by sync() means the
            # controller is already synchronized. It is a benign response,
            # and does not need a second health probe or another sync attempt.
            if cls._last_sync_rx_empty and cls._cached_port is not None:
                _log("ℹ ISTJ CONTROLLER already synchronized (empty sync reply).", False)
                return "ALREADY_SYNCED"

            # Non-empty invalid replies still require an independent valid
            # response before allowing relay-dependent operations.
            if cls._cached_port is not None and cls.get_device_info() is not None:
                _log("ℹ ISTJ CONTROLLER already synchronized / pre-synced.", False)
                return "ALREADY_SYNCED"

            if attempt < max_attempts:
                _log(f"🔄 ISTJ CONTROLLER not ready yet — retrying... ({attempt}/{max_attempts})", False)
                time.sleep(delay)

        _log(
            f"❌ ISTJ CONTROLLER unavailable after recovery attempts: "
            f"{cls._last_sync_error or 'no validated response'}",
            True,
        )
        return "CONTROLLER_UNAVAILABLE"

    @classmethod
    def prepare_and_sync(cls, max_attempts: int = 10, delay: float = 1.0,
                         screen=None, abort_event=None,
                         return_metadata: bool = False,
                         candidate_limit: int | None = None,
                         reuse_unlisted_authoritative: bool = False) -> str | dict:
        """Enumerate ISTJ candidates, open/reuse one handle, then sync directly.

        Startup discovery and serial I/O run under ``_bus_lock``. Candidate
        selection uses the existing USB VID/description filter. A valid sync
        ACK confirms communication; an empty response is accepted as the
        established ALREADY_SYNCED condition after enumeration, successful
        open and successful sync write. pySerial represents both an intentional
        empty response and a no-byte read timeout as b'', so this code cannot
        distinguish those cases and currently maps both to ALREADY_SYNCED.

        ``return_metadata=True`` keeps the legacy string result as the default
        while returning the exact successful port for callers that need to
        report the connection details.
        """
        def readiness_result(status: str, port: str | None = None):
            if return_metadata:
                return {
                    "status": status,
                    "port": port,
                    "error": cls._last_sync_error,
                }
            return status

        sync_tx = bytearray([0x02, 0x35, 0x02, 0xFF, 0x00, 0x98, 0x03, 0x0D])

        def validate_sync(frame):
            if len(frame) != 8:
                return False
            start, slave, length, command, state, crc, end, eof = frame
            return (
                start == 0x02 and slave == 0x35 and length == 0x02
                and command == 0xFF and state == 0x01 and end == 0x03 and eof == 0x0D
                and cls.crc8([start, slave, length, command, state, end, eof]) == crc
            )

        cls._last_sync_error = ""
        cls._last_sync_rx_empty = False
        attempts = max(1, int(max_attempts))
        for attempt in range(1, attempts + 1):
            if abort_event is not None and abort_event.is_set():
                cls._last_sync_error = "Startup cancelled."
                print(
                    f"[ISTJ RECOVERY] COM discovery cancelled source="
                    f"{getattr(screen, '_abort_source', 'unknown') if screen is not None else 'unknown'}"
                )
                return readiness_result("CONTROLLER_UNAVAILABLE")

            attempt_error = "No matching ISTJ COM port was enumerated."
            with cls._bus_lock:
                cls._load_connection_from_registry_locked()
                try:
                    ports = cls._get_stm32_ports()
                except Exception:
                    ports = []
                    attempt_error = "COM port enumeration failed."

                port_names = [port.device for port in ports]
                if port_names:
                    print(f"[ISTJ RECOVERY] COM port detected candidates={port_names}")
                current = cls._default_state_conn
                current_port = cls._cached_port
                current_open = bool(current is not None and getattr(current, "is_open", False))
                # A live authoritative handle remains the sole owner even if
                # Windows temporarily omits its COM port from enumeration.
                if (current_open and current_port
                        and getattr(current, "port", None) == current_port
                        and (current_port in port_names or reuse_unlisted_authoritative)):
                    print(f"[ISTJ RECOVERY] Existing connection reusable port={current_port}")
                    candidates = [(current_port, current)] + [
                        (port_name, None) for port_name in port_names if port_name != current_port
                    ]
                else:
                    print("[ISTJ RECOVERY] Existing connection unavailable; replacement required")
                    if current is not None:
                        try:
                            current.close()
                        except Exception:
                            cls._last_sync_error = "A stale ISTJ serial handle could not be released."
                            return readiness_result("CONTROLLER_UNAVAILABLE")
                    cls._default_state_conn = None
                    cls._cached_port = None
                    candidates = [(port_name, None) for port_name in port_names]

                if candidate_limit is not None:
                    candidates = candidates[:max(0, int(candidate_limit))]
                for port_name, handle in candidates:
                    if abort_event is not None and abort_event.is_set():
                        cls._last_sync_error = "Startup cancelled."
                        print(
                            f"[ISTJ RECOVERY] COM discovery cancelled source="
                            f"{getattr(screen, '_abort_source', 'unknown') if screen is not None else 'unknown'}"
                        )
                        return readiness_result("CONTROLLER_UNAVAILABLE")
                    opened_here = handle is None
                    session_generation = None
                    try:
                        if cls._session_registry is not None:
                            try:
                                session_generation = cls._session_registry.get("istj").generation
                            except Exception:
                                pass
                        if handle is None:
                            handle = serial.Serial(port_name, cls.BAUDRATE, timeout=0.05)
                        if (not getattr(handle, "is_open", False)
                                or getattr(handle, "port", None) != port_name):
                            raise RuntimeError(
                                f"ISTJ serial candidate failed open/port validation for {port_name}."
                            )
                        print(
                            f"[ISTJ SYNC] Serial session availability checked "
                            f"port={port_name} open={bool(getattr(handle, 'is_open', False))} "
                            f"generation={session_generation}"
                        )
                        # Publish ownership before protocol I/O. This allows
                        # every ISTJ consumer to resolve this same handle as
                        # soon as it has passed serial-open validation.
                        if not cls._publish_connection_locked(
                                handle, port_name, expected_generation=session_generation):
                            raise RuntimeError(cls._last_default_state_error or
                                               "Could not publish validated ISTJ connection.")
                        published_generation = session_generation
                        if cls._session_registry is not None:
                            try:
                                published_generation = cls._session_registry.get("istj").generation
                            except Exception:
                                pass
                        print(
                            f"[ISTJ RECOVERY] Session validated port={port_name} "
                            f"generation={published_generation}"
                        )
                        print(f"[ISTJ RECOVERY] Replacement session published port={port_name}")
                        handle.reset_input_buffer()
                        print(f"[ISTJ SYNC] Actual frame transmission started port={port_name}")
                        handle.write(sync_tx)
                        print(f"[ISTJ SYNC TX] Actual command/frame transmitted port={port_name} frame={sync_tx.hex(' ')}")
                        reply = cls._read_exact_frame(handle, 8)
                        print(f"[ISTJ SYNC RX] Response received port={port_name} bytes={reply.hex(' ') if reply else '<empty>'}")
                        cls._last_sync_rx_empty = len(reply) == 0
                        if validate_sync(reply):
                            cls._last_sync_error = ""
                            print(f"[ISTJ SYNC] COM connection recovered and SYNC confirmed port={port_name}")
                            print(f"[ISTJ RECOVERY] Replacement session published port={port_name}")
                            return readiness_result("SYNC_CONFIRMED", port_name)
                        if cls._last_sync_rx_empty:
                            cls._last_sync_error = ""
                            print(f"[ISTJ SYNC] COM connection recovered port={port_name}")
                            print(f"[ISTJ RECOVERY] Replacement session published port={port_name}")
                            print(f"[ISTJ SYNC] ALREADY_SYNCED port={port_name}")
                            return readiness_result("ALREADY_SYNCED", port_name)

                        attempt_error = "ISTJ synchronization response was invalid."
                    except Exception as exc:
                        cls._last_sync_rx_empty = False
                        print(f"[ISTJ SYNC] Transmission failed port={port_name} error={type(exc).__name__}: {exc}")
                        if handle is None:
                            attempt_error = (
                                f"ISTJ COM port {port_name} unavailable/busy or inaccessible: "
                                f"{type(exc).__name__}: {exc}"
                            )
                        else:
                            attempt_error = f"ISTJ serial transmission failed: {type(exc).__name__}: {exc}"

                    # Close a failed candidate before trying another port. This
                    # also releases a cached authoritative handle if it failed.
                    if handle is not None:
                        if handle is cls._default_state_conn:
                            if not cls._invalidate_connection_locked(attempt_error, close=True):
                                cls._last_sync_error = "A failed ISTJ serial handle could not be released."
                                return readiness_result("CONTROLLER_UNAVAILABLE")
                        elif opened_here:
                            try:
                                handle.close()
                            except Exception:
                                cls._last_sync_error = "A failed ISTJ serial handle could not be released."
                                return readiness_result("CONTROLLER_UNAVAILABLE")

            cls._last_sync_error = attempt_error
            if attempt < attempts and delay > 0:
                time.sleep(delay)

        if not cls._last_sync_error:
            cls._last_sync_error = "ISTJ controller unavailable after bounded COM discovery and sync attempts."
        print(f"[ISTJ SYNC] Controller unavailable before successful transmission: {cls._last_sync_error}")
        return readiness_result("CONTROLLER_UNAVAILABLE")

    @classmethod
    def recover_and_sync_once(cls, screen=None, abort_event=None,
                              readiness_timeout=None, poll_interval=None) -> str:
        """Serialize automatic and operator-triggered recovery operations."""
        timeout = (cls.ISTJ_READINESS_TIMEOUT if readiness_timeout is None
                   else max(0.0, float(readiness_timeout)))
        interval = (cls.ISTJ_READINESS_POLL_INTERVAL if poll_interval is None
                    else max(0.01, float(poll_interval)))
        deadline = time.monotonic() + timeout
        while not cls._recovery_lock.acquire(blocking=False):
            if abort_event is not None and abort_event.is_set():
                return "ABORTED"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                cls._last_sync_error = "Another ISTJ recovery is still active."
                print(
                    f"[ISTJ RECOVERY] Existing recovery remained active through readiness timeout "
                    f"thread_id={threading.get_ident()}"
                )
                return "CONTROLLER_UNAVAILABLE"
            wait_for = min(interval, remaining)
            if abort_event is not None:
                if abort_event.wait(wait_for):
                    return "ABORTED"
            else:
                time.sleep(wait_for)
        try:
            return cls._recover_and_sync_polling(
                screen=screen, abort_event=abort_event,
                readiness_timeout=max(0.0, deadline - time.monotonic()),
                poll_interval=interval,
            )
        finally:
            cls._recovery_lock.release()

    @classmethod
    def _recover_and_sync_polling(cls, screen=None, abort_event=None,
                                  readiness_timeout=None, poll_interval=None) -> str:
        """Boundedly wait for the authoritative ISTJ COM port, then sync once.

        Automatic recovery and the operator Retry callback both enter here.
        There is no unconditional initial sleep: the first discovery is
        immediate, and subsequent polls wait only after a COM availability or
        open/busy failure. Protocol and serial transport failures remain
        failures and are surfaced to the existing Retry/Abort popup.
        """
        timeout = (cls.ISTJ_READINESS_TIMEOUT if readiness_timeout is None
                   else max(0.0, float(readiness_timeout)))
        interval = (cls.ISTJ_READINESS_POLL_INTERVAL if poll_interval is None
                    else max(0.01, float(poll_interval)))
        started = time.monotonic()
        deadline = started + timeout
        attempt = 0
        print(
            f"[ISTJ RECOVERY] Automatic readiness polling started timeout_s={timeout:.2f} "
            f"poll_interval_s={interval:.2f} thread_id={threading.get_ident()}"
        )
        is_cancelled = bool(abort_event is not None and abort_event.is_set())
        print(
            f"[ISTJ RECOVERY] Cancellation requested: {str(is_cancelled).lower()} "
            f"source={getattr(screen, '_abort_source', 'unknown') if screen is not None else 'unknown'}"
        )
        if is_cancelled:
            return "ABORTED"
        while True:
            if abort_event is not None and abort_event.is_set():
                return "ABORTED"
            attempt += 1
            elapsed = time.monotonic() - started
            generation = None
            if cls._session_registry is not None:
                try:
                    generation = cls._session_registry.get("istj").generation
                except Exception:
                    pass
            print(
                f"[ISTJ RECOVERY] COM availability check attempt={attempt} "
                f"elapsed_s={elapsed:.3f} thread_id={threading.get_ident()} "
                f"generation={generation}"
            )
            readiness = cls.prepare_and_sync(
                max_attempts=1, delay=0, screen=screen, abort_event=abort_event,
                return_metadata=True, candidate_limit=1,
                reuse_unlisted_authoritative=True,
            )
            if abort_event is not None and abort_event.is_set():
                return "ABORTED"
            status = readiness.get("status") if isinstance(readiness, dict) else readiness
            error = readiness.get("error", "") if isinstance(readiness, dict) else ""
            if status in ("ALREADY_SYNCED", "SYNC_CONFIRMED"):
                print(
                    f"[ISTJ SYNC] {status} elapsed_s={time.monotonic()-started:.3f} "
                    f"attempt={attempt} thread_id={threading.get_ident()}"
                )
                return status
            # Poll only while enumeration/open says the COM port is not yet
            # available. A protocol rejection or an attempted serial write
            # failure is a genuine recovery failure, not readiness delay.
            retryable = (
                not error
                or "no matching istj com port" in error.lower()
                or "unavailable/busy or inaccessible" in error.lower()
                or "enumeration failed" in error.lower()
            )
            if not retryable or time.monotonic() >= deadline:
                break
            print(
                f"[ISTJ RECOVERY] COM unavailable; waiting for next poll error={error!r} "
                f"elapsed_s={time.monotonic()-started:.3f} attempt={attempt}"
            )
            if abort_event is not None:
                if abort_event.wait(min(interval, max(0.0, deadline - time.monotonic()))):
                    return "ABORTED"
            else:
                time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
        print(
            f"[ISTJ RECOVERY] Popup required after readiness timeout/failure "
            f"elapsed_s={time.monotonic()-started:.3f} attempts={attempt} "
            f"thread_id={threading.get_ident()} error={getattr(cls, '_last_sync_error', '')}"
        )
        return "CONTROLLER_UNAVAILABLE"

    @staticmethod
    def crc8(data) -> int:
        crc = 0x00
        for byte in data:
            crc ^= byte
            for _ in range(8):
                crc = ((crc << 1) ^ 0x07) & 0xFF if (crc & 0x80) else (crc << 1) & 0xFF
        return crc

    # ─── Port scanner ─────────────────────────────────────────────────────────
    @classmethod
    def _get_stm32_ports(cls):
        ports = []
        for p in serial.tools.list_ports.comports():
            desc = p.description or ""
            desc_upper = desc.upper()
            if any(k in desc for k in ["Bluetooth", "Wireless", "Intel", "Modem"]):
                continue
            if (p.vid == 0x0483 or
                    "STM32"      in desc_upper or
                    "ISTJ"       in desc_upper or
                    "ST-LINK"    in desc_upper or
                    "USB SERIAL" in desc_upper):
                ports.append(p)
        return ports

    @classmethod
    def _port_still_valid(cls, device: str) -> bool:
        """
        OS-level identity check only — no serial traffic, no _bus_lock.
        Confirms the cached port still exists AND still looks like the
        ISTJ (guards against Windows reassigning the same COM number to
        an unrelated device). Never treated as proof of a live handshake.
        """
        for p in serial.tools.list_ports.comports():
            if p.device != device:
                continue
            desc = p.description or ""
            if any(k in desc for k in ["Bluetooth", "Wireless", "Intel", "Modem"]):
                return False
            return p.vid == 0x0483 or any(
                k in desc for k in ["STM32", "ST-Link", "ISTJ", "USB Serial"]
            )
        return False  # not enumerated at all anymore

    @classmethod
    def get_cached_or_discover_port(cls) -> str | None:
        """
        SINGLE authoritative ISTJ port resolver (Req #8/#9). Every caller
        that needs "the ISTJ COM port" — DeviceMonitor's screen-lifecycle
        code included — goes through this, so there's exactly one cache
        (_cached_port) instead of parallel unsynced ones.

        Fast path : cached port still enumerated + still identity-matches
                    → returned as-is, no enumeration of anything else.
        Fallback  : cached port missing/invalid → full rescan, first
                    ISTJ-identified port found is cached and returned.
        """
        with cls._bus_lock:
            _handle, central_port = cls._load_connection_from_registry_locked()
            if central_port:
                return central_port
            if cls._cached_port and cls._port_still_valid(cls._cached_port):
                return cls._cached_port

            cls._cached_port = None
            candidates = cls._get_stm32_ports()
            if candidates:
                cls._cached_port = candidates[0].device
            return cls._cached_port

    # ─── Robust frame receiver ──────────────────────────────────────────────
    @classmethod
    def _read_exact_frame(cls, ser, expected_length: int = 8) -> bytes:
        """
        Accumulate bytes from `ser` until exactly `expected_length` bytes have
        been received or the receive deadline expires.

        Tolerates an initial empty read and multi-chunk (partial) reads.
        Returns whatever was collected — 0, partial, or `expected_length`
        bytes — never raises on timeout. Both protocol silence and an expired read with no bytes appear as b'';
        callers cannot distinguish them without another protocol-level signal.
        """
        buffer = bytearray()
        deadline = time.monotonic() + cls.RECEIVE_DEADLINE

        while len(buffer) < expected_length and time.monotonic() < deadline:
            chunk = ser.read(expected_length - len(buffer))
            if chunk:
                buffer.extend(chunk)
            else:
                time.sleep(0.02)

        return bytes(buffer)

    @classmethod
    def send_and_validate(cls, cmd_byte: int, tx_state: int,
                          expected_rx_state: int | None = None) -> bool:
        """
        Build and send an 8-byte command frame, then validate the 8-byte reply.

        TX frame : 02 35 02 CMD TX_STATE CRC 03 0D
        RX frame : 02 07 02 CMD RX_STATE CRC 03 0D   (slave=0x07 in response)

        Reuses the shared persistent connection (_default_state_conn) if
        already open on the cached port — no open, no sound. Only opens
        fresh (and keeps THAT open too) if there's no persistent connection
        yet, or it just proved dead.
        """
        if expected_rx_state is None:
            expected_rx_state = tx_state

        body = [0x02, 0x35, 0x02, cmd_byte, tx_state, 0x03, 0x0D]
        body.insert(5, cls.crc8(body))
        tx = bytearray(body)

        def _validate(rx: bytes) -> bool:
            start, slave, length, rc, rst, rcrc, end, eof = rx
            if (start != 0x02 or slave != 0x07 or length != 0x02 or
                    rc != cmd_byte or rst != expected_rx_state or
                    end != 0x03 or eof != 0x0D):
                print(f"[RELAY RX] Invalid frame for CMD=0x{cmd_byte:02X}: {rx.hex(' ')}")
                return False
            if cls.crc8([start, slave, length, rc, rst, end, eof]) != rcrc:
                print(f"[RELAY RX] CRC failure for CMD=0x{cmd_byte:02X}: {rx.hex(' ')}")
                return False
            return True

        def _try_port(port_device: str) -> bool:
            ser = None
            try:
                ser = serial.Serial(port_device, cls.BAUDRATE, timeout=0.05)
                ser.reset_input_buffer()
                ser.write(tx)
                time.sleep(0.3)
                rx = cls._read_exact_frame(ser, 8)

                if len(rx) == 0:
                    print(f"[RELAY RX] Empty response for CMD=0x{cmd_byte:02X} STATE=0x{tx_state:02X} on {port_device}")
                    ser.close()
                    return False
                if len(rx) != 8:
                    print(f"[RELAY RX] Partial response for CMD=0x{cmd_byte:02X}: "
                          f"received {len(rx)}/8 bytes on {port_device}: {rx.hex(' ')}")
                    ser.close()
                    return False
                if not _validate(rx):
                    ser.close()
                    return False

                if not cls._publish_connection_locked(ser, port_device):
                    try:
                        ser.close()
                    except Exception:
                        pass
                    return False
                return True

            except Exception as e:
                print(f"[RELAY TX] Exception on cached/candidate port {port_device}: {e}")
                try:
                    if ser is not None:
                        ser.close()
                except Exception:
                    pass
                if ser is cls._default_state_conn:
                    cls._invalidate_connection_locked(
                        "ISTJ relay connection candidate failed."
                    )
                return False

        with cls._bus_lock:
            # ── Reuse the shared persistent connection if already open on
            # the cached port — no open, no sound. ──
            cls._load_connection_from_registry_locked()
            ser = cls._default_state_conn
            if (cls._cached_port is not None and ser is not None
                    and getattr(ser, "is_open", False)
                    and getattr(ser, "port", None) == cls._cached_port):
                if cls._send_on_open_conn(ser, cmd_byte, tx_state, expected_rx_state):
                    return True
                # Reused connection just failed — stop trusting it.
                try:
                    ser.close()
                except Exception:
                    pass
                cls._invalidate_connection_locked("ISTJ relay communication failed.")

            # ── Fast path: try the cached port directly, no enumeration ──
            if cls._cached_port is not None:
                if _try_port(cls._cached_port):
                    return True
                cls._cached_port = None

            # ── Slow path: only runs when there's no cached port yet, or the
            # cached one just failed. This is the only place that still
            # calls _get_stm32_ports() (i.e. comports() device enumeration).
            for port in cls._get_stm32_ports():
                if _try_port(port.device):
                    cls._cached_port = port.device   # remember it for next call
                    return True

            return False

    # ─── Retry helper ─────────────────────────────────────────────────────────
    # (unchanged — send_with_retry, _psu_seems_down, _prompt_psu_recovery_or_abort,
    #  _handle_relay_command_failure, _prompt_retry_or_abort, _escalate all stay
    #  exactly as in the original file)
    
    @classmethod
    def _send_on_open_conn(cls, ser, cmd_byte: int, tx_state: int,
                            expected_rx_state: int | None = None) -> bool:
        """
        Same frame build + validate logic as send_and_validate(), but reuses
        an already-open serial.Serial instead of opening/closing per call.
        Caller is responsible for holding _bus_lock for the whole sweep and
        for opening/closing `ser`.
        """
        if expected_rx_state is None:
            expected_rx_state = tx_state

        body = [0x02, 0x35, 0x02, cmd_byte, tx_state, 0x03, 0x0D]
        body.insert(5, cls.crc8(body))
        tx = bytearray(body)

        try:
            ser.reset_input_buffer()
            ser.write(tx)
            time.sleep(0.3)
            rx = cls._read_exact_frame(ser, 8)
        except Exception as e:
            print(f"[RELAY TX] Write/read failed on persistent conn (CMD=0x{cmd_byte:02X}): {e}")
            return False

        if len(rx) != 8:
            print(f"[RELAY RX] Bad length for CMD=0x{cmd_byte:02X}: {len(rx)}/8 bytes: {rx.hex(' ')}")
            return False

        start, slave, length, rc, rst, rcrc, end, eof = rx
        if (start != 0x02 or slave != 0x07 or length != 0x02 or
                rc != cmd_byte or rst != expected_rx_state or
                end != 0x03 or eof != 0x0D):
            print(f"[RELAY RX] Invalid frame for CMD=0x{cmd_byte:02X}: {rx.hex(' ')}")
            return False
        if cls.crc8([start, slave, length, rc, rst, end, eof]) != rcrc:
            print(f"[RELAY RX] CRC failure for CMD=0x{cmd_byte:02X}: {rx.hex(' ')}")
            return False
        return True
    
    
    @classmethod
    def set_default_states(cls, _recovery_attempt: int = 0) -> bool:

        relay_off_commands = [
        # ── Priority group: turn these off FIRST ──
        ("J29", 0x2D), ("J26", 0x2A), ("J23", 0x27),
        ("J18", 0x22), ("J19", 0x23), ("J20", 0x24), ("J21", 0x25), ("J22", 0x26),
        ("J07", 0x17), ("J08", 0x18), ("J09", 0x19), ("J10", 0x1A), ("J11", 0x1B),
        ("J27", 0x2B), ("J24", 0x28),
        ("S01", 0x60), ("S02", 0x61), ("S03", 0x62), ("S04", 0x63),
        ("S05", 0x64), ("S06", 0x65), ("S07", 0x66), ("S08", 0x67),
        ("S09", 0x68), ("S10", 0x69), ("S11", 0x6A), ("S12", 0x6B),
        ("S13", 0x6C), ("S14", 0x6D), ("S15", 0x6E), ("S16", 0x6F),
        ("S17", 0x70), ("S18", 0x71), ("S19", 0x72),

        # ── Remaining relays ──
        ("S26", 0x79), ("S27", 0x7A), ("S28", 0x7B), ("S29", 0x7C),
        ("S30", 0x7D), ("S31", 0x7E), ("S32", 0x7F), ("S33", 0x80),
        ("S34", 0x81), ("S35", 0x82), ("S36", 0x83),
        ("J12", 0x1C), ("J13", 0x1D), ("J14", 0x1E), ("J15", 0x1F),
        ("J16", 0x20), ("J30", 0x2E), ("J31", 0x2F), ("J32", 0x30),
        ("J33", 0x31), ("J34", 0x32), ("J35", 0x33), ("J36", 0x34),
        ("J37", 0x35), ("J38", 0x36), ("J39", 0x37), ("J40", 0x38),
        ("J41", 0x39), ("J42", 0x3A), ("J43", 0x3B), ("J44", 0x3C),
        ("J45", 0x3D), ("J46", 0x3E), ("J47", 0x3F), ("J48", 0x40),
        ("J49", 0x41), ("J50", 0x42), ("J51", 0x43), ("J52", 0x44),
        ("J53", 0x45), ("J54", 0x46),
        ("J67", 0x53), ("J68", 0x54),
        ("J70", 0x56), ("J71", 0x57),("S24", 0x77), ("S25", 0x78),("S23", 0x76),("S21", 0x74), ("S22", 0x75), 
    ]

        # NOTE: Switched from per-command open/close (which caused ~90
        # USB open/close cycles per sweep, showing up as repeated device
        # detect/disconnect events) to a single persistent connection held
        # open for the whole sweep. UNLIKE the earlier reverted attempt,
        # this does NOT touch the PSU/oscilloscope listeners — they keep
        # running exactly as before. Only the connection-per-command
        # pattern changes; if this still destabilizes PSU/scope on this
        # hardware, the listener-pausing was not the actual cause and this
        # persistent-connection approach itself needs to be reverted.
        failed = []
        cls._last_default_state_error = ""
        consecutive_fail_count = 0
        recent_failed_batch = []   # (name, cmd) pairs for the CURRENT consecutive-fail streak
        RELAY_RETRIES = 3   # per-relay retries — one flaky send shouldn't count as a failure
        restart_sweep = False   # set True when operator chooses Retry — instead of limping
                                 # through the remaining relays with a possibly-bad connection,
                                 # rediscover/synchronize, then re-run the ENTIRE sweep
                                 # from scratch after releasing the lock
        retry_exhausted = False
        abort_requested = False # set True when operator chooses Abort — instead of raising
                                 # immediately while still holding _bus_lock, break out cleanly
                                 # and call abort_test_internal() directly once the lock is
                                 # released, THEN raise to unwind the rest of the test flow
        screen = cls._active_screen
        with cls._bus_lock:
            # ── STRICT cache-only: NEVER enumerate COM ports / USB devices
            # from this method. If nothing has been cached yet (no relay
            # command or sync() has succeeded so far), fail fast instead of
            # scanning — the cache gets populated by whichever
            # send_and_validate() / _send_raw_and_check() call runs first
            # elsewhere (e.g. STM32RelayController.sync() at test start).
            cls._load_connection_from_registry_locked()
            port_device = cls._cached_port
            if port_device is None:
                cls._last_default_state_error = "No cached ISTJ port is available for relay reset."
                cls._log_default_state_diagnostic(
                    "No cached ISTJ CONTROLLER port; default-state sweep skipped. "
                    "The reset does not scan for ports. Run sync() or any relay command "
                    "first to establish the cached port.",
                )
                return False

            # ── Reuse the persistent connection if it's already open on the
            # same port — no open, no sound. Only opens fresh if this is the
            # very first sweep, or a previous sweep tore the connection down
            # after a real failure.
            ser = cls._default_state_conn
            reused = (
                ser is not None
                and getattr(ser, "is_open", False)
                and getattr(ser, "port", None) == port_device
            )

            if not reused:
                try:
                    ser = serial.Serial(port_device, cls.BAUDRATE, timeout=0.05)
                    time.sleep(0.3)   # settle once, up front — not per command
                    if not cls._publish_connection_locked(ser, port_device):
                        ser.close()
                        return False
                except Exception as e:
                    cls._last_default_state_error = (
                        f"Could not open cached ISTJ port {port_device}: {type(e).__name__}: {e}"
                    )
                    cls._log_default_state_diagnostic(
                        f"Failed to open cached ISTJ port {port_device}: "
                        f"{type(e).__name__}: {e}"
                    )
                    cls._cached_port = None   # cached port no longer trustworthy
                    cls._default_state_conn = None
                    return False

            connection_broke = False
            total_relays = len(relay_off_commands)
            cls._emit_default_progress("start", total_relays)
            if screen is not None and screen.abort_event.is_set():
                cls._emit_default_progress("abort")
                return False
            try:
                for idx, (name, cmd) in enumerate(relay_off_commands):
                    screen = cls._active_screen
                    cls._emit_default_progress("relay_start", idx, total_relays, name)
                    relay_ok = False
                    for attempt in range(1, RELAY_RETRIES + 1):
                        command_ok = cls._send_on_open_conn(ser, cmd, 0x00)
                        if command_ok:
                            relay_ok = True
                            break
                        if attempt < RELAY_RETRIES:
                            time.sleep(0.15)
                    time.sleep(0.15)   # settle delay after every relay, success or fail
                    cls._emit_default_progress("relay_done", idx + 1, total_relays, name, relay_ok)

                    if relay_ok:
                        if consecutive_fail_count:
                            print(f"[DEFAULT STATE] {name} → OFF ✓ (recovered after {consecutive_fail_count} prior failures)")
                        else:
                            print(f"[DEFAULT STATE] {name} → OFF ✓")
                        consecutive_fail_count = 0
                        recent_failed_batch = []
                    else:
                        failed.append(name)
                        consecutive_fail_count += 1
                        recent_failed_batch.append((name, cmd))
                        print(
                            f"[DEFAULT STATE] {name} failed after {RELAY_RETRIES} attempts "
                            f"({consecutive_fail_count} consecutive real failures)"
                        )

                        if consecutive_fail_count >= 5:
                            print(
                                "[DEFAULT STATE] 5 relays failed consecutively even after "
                                "individual retries — pausing sweep to ask operator whether "
                                "to retry or abort."
                            )
                            failed_names = [n for n, _ in recent_failed_batch]
                            cls._emit_default_progress("pause")   # hide progress popup so it can't cover the prompt
                            choice = cls._prompt_relay_reset_retry_or_abort(failed_names)
                            if screen is not None and screen.abort_event.is_set():
                                choice = "abort"

                            if choice == "retry":
                                if _recovery_attempt >= cls.MAX_DEFAULT_RESET_RECONNECT_RETRIES:
                                    retry_exhausted = True
                                    connection_broke = True
                                    cls._last_default_state_error = (
                                        "Relay reset recovery attempts exhausted after "
                                        f"{_recovery_attempt} reconnect attempt(s)."
                                    )
                                    print(f"[DEFAULT STATE] {cls._last_default_state_error}")
                                    break
                                print(
                                    "[DEFAULT STATE] Operator chose to retry — re-running the "
                                    "ENTIRE default-state sweep from the start (retrying just "
                                    "the failed batch inline didn't hold up, so this restarts "
                                    "clean instead of limping through the rest)."
                                )
                                restart_sweep = True
                                # ── Force a fresh connection on the retry pass. The
                                # persistent connection can still report is_open=True
                                # even after the USB cable was unplugged/replugged —
                                # reusing it silently kept writing into a dead handle,
                                # which is why Retry appeared to do nothing and failed
                                # instantly. Closing it here forces the recursive
                                # set_default_states() call below to open the port fresh.
                                connection_broke = True
                                break
                            else:
                                print(
                                    "[DEFAULT STATE] Operator chose to abort — will call "
                                    "abort_test_internal() directly once _bus_lock is released."
                                )
                                abort_requested = True
                                connection_broke = True
                                break
            except Exception as exc:
                cls._last_default_state_error = (
                    f"Relay sweep raised {type(exc).__name__}: {exc}"
                )
                connection_broke = True
                cls._emit_default_progress("abort")
                raise
            finally:
                # Do NOT close on every sweep — only if it just proved
                # unreliable, so the next call is forced to reopen fresh.
                if connection_broke:
                    try:
                        ser.close()
                    except Exception as exc:
                        cls._default_state_conn = ser  # retain ownership; never open a competing handle
                        cls._last_default_state_error = (
                            f"Could not release stale ISTJ handle: {type(exc).__name__}: {exc}"
                        )
                    else:
                        cls._invalidate_connection_locked(
                            "ISTJ relay sweep communication failed."
                        )

            # Sweep completed without escalating — this port is proven good,
            # keep the cache in sync so send_and_validate() also benefits.
            # Skip this if we're about to restart or abort: a restart
            # re-establishes it on its own recursive pass, and on abort the
            # port is untrusted anyway (connection_broke was set True, so
            # _default_state_conn is already cleared by the finally above).
            if not restart_sweep and not abort_requested:
                cls._cached_port = port_device

        # Retry only after releasing the non-reentrant bus lock. The stale
        # handle and cached COM reference have been retired above; discovery
        # and synchronization must establish a fresh usable session first.
        if restart_sweep:
            attempts_used = cls._recover_default_reset_after_retry(
                failed, _recovery_attempt, "Relay",
            )
            if attempts_used is None:
                cls._emit_default_progress("end", list(failed))
                cls._log_default_state_diagnostic(cls._last_default_state_error)
                return False
            time.sleep(0.3)
            return cls.set_default_states(_recovery_attempt=attempts_used)

        if retry_exhausted:
            cls._emit_default_progress("end", list(failed))
            cls._log_default_state_diagnostic(cls._last_default_state_error)
            if screen is not None and getattr(screen, "abort_event", None) is not None:
                screen.abort_event.set()
            return False

        # ── Operator chose Abort — go straight to abort_test_internal()
        # instead of just setting abort_event and hoping the raised
        # exception eventually unwinds into cleanup somewhere upstream.
        # _bus_lock is free here, so this is safe to call directly.
        # reset_relays=False: relay comms just proved unreliable, no point
        # re-sweeping them now. Still raise afterward — abort_test_internal()
        # only does cleanup, it doesn't stop execution on its own, so
        # without the raise whatever called set_default_states() (e.g. a
        # test stage function) would keep running against state
        # abort_test_internal() just tore down (test_running=False,
        # buttons re-enabled, config unlocked, etc.).
        if abort_requested:
            cls._emit_default_progress("abort")     # hide popup, operator chose Abort
            screen = cls._active_screen
            if screen is not None:
                try:
                    screen.abort_test_internal(reset_relays=False)
                except Exception as e:
                    print(f"[DEFAULT STATE] abort_test_internal() failed: {e}")
            raise TestAbortRequested("TEST_ABORTED_BY_USER")

        cls._emit_default_progress("end", list(failed))

        if failed:
            cls._log_default_state_diagnostic(
                f"Sweep completed with unacknowledged relays: {failed}"
            )
            return False

        print("[DEFAULT STATE] All relays OFF ✓")
        return True
    
    @classmethod
    def set_default_states_jb(cls, _recovery_attempt: int = 0) -> bool:

        relay_off_commands = [
        # ── Priority group: turn these off FIRST ──
        ("J26", 0x2A), ("J23", 0x27),
        ("J18", 0x22), ("J19", 0x23), ("J20", 0x24), ("J21", 0x25), ("J22", 0x26),
        ("J07", 0x17), ("J08", 0x18), ("J09", 0x19), ("J10", 0x1A), ("J11", 0x1B),
        ("J24", 0x28),
        ("S01", 0x60), ("S02", 0x61), ("S03", 0x62), ("S04", 0x63),
        ("S05", 0x64), ("S06", 0x65), ("S07", 0x66), ("S08", 0x67),
        ("S09", 0x68), ("S10", 0x69), ("S11", 0x6A), ("S12", 0x6B),
        ("S13", 0x6C), ("S14", 0x6D), ("S15", 0x6E), ("S16", 0x6F),
        ("S17", 0x70), ("S18", 0x71), ("S19", 0x72),

        # ── Remaining relays ──
        ("S26", 0x79), ("S27", 0x7A), ("S28", 0x7B), ("S29", 0x7C),
        ("S30", 0x7D), ("S32", 0x7F), ("S33", 0x80),
        ("S34", 0x81), ("S35", 0x82), ("S36", 0x83),
        ("J12", 0x1C), ("J13", 0x1D), ("J14", 0x1E), ("J15", 0x1F),
        ("J16", 0x20), ("J30", 0x2E), ("J31", 0x2F), ("J32", 0x30),
        ("J33", 0x31), ("J34", 0x32), ("J35", 0x33), ("J36", 0x34),
        ("J37", 0x35), ("J38", 0x36), ("J39", 0x37), ("J40", 0x38),
        ("J41", 0x39), ("J42", 0x3A), ("J43", 0x3B), ("J44", 0x3C),
        ("J45", 0x3D), ("J46", 0x3E), ("J47", 0x3F), ("J48", 0x40),
        ("J49", 0x41), ("J50", 0x42), ("J51", 0x43), ("J52", 0x44),
        ("J53", 0x45), ("J54", 0x46),
        ("J67", 0x53), ("J68", 0x54),
        ("J70", 0x56), ("J71", 0x57),("S24", 0x77), ("S25", 0x78),
    ]

        # NOTE: Switched from per-command open/close (which caused ~90
        # USB open/close cycles per sweep, showing up as repeated device
        # detect/disconnect events) to a single persistent connection held
        # open for the whole sweep. UNLIKE the earlier reverted attempt,
        # this does NOT touch the PSU/oscilloscope listeners — they keep
        # running exactly as before. Only the connection-per-command
        # pattern changes; if this still destabilizes PSU/scope on this
        # hardware, the listener-pausing was not the actual cause and this
        # persistent-connection approach itself needs to be reverted.
        failed = []
        consecutive_fail_count = 0
        recent_failed_batch = []   # (name, cmd) pairs for the CURRENT consecutive-fail streak
        RELAY_RETRIES = 3   # per-relay retries — one flaky send shouldn't count as a failure
        restart_sweep = False   # set True when operator chooses Retry — instead of limping
                                 # through the remaining relays with a possibly-bad connection,
                                 # rediscover/synchronize, then re-run the ENTIRE sweep
                                 # from scratch after releasing the lock
        retry_exhausted = False
        abort_requested = False # set True when operator chooses Abort — instead of raising
                                 # immediately while still holding _bus_lock, break out cleanly
                                 # and call abort_test_internal() directly once the lock is
                                 # released, THEN raise to unwind the rest of the test flow
        screen = cls._active_screen
        with cls._bus_lock:
            # ── STRICT cache-only: NEVER enumerate COM ports / USB devices
            # from this method. If nothing has been cached yet (no relay
            # command or sync() has succeeded so far), fail fast instead of
            # scanning — the cache gets populated by whichever
            # send_and_validate() / _send_raw_and_check() call runs first
            # elsewhere (e.g. STM32RelayController.sync() at test start).
            cls._load_connection_from_registry_locked()
            port_device = cls._cached_port
            if port_device is None:
                print(
                    "[DEFAULT STATE] No cached ISTJ CONTROLLER port yet — skipping relay "
                    "reset without scanning. Run sync() or any relay command "
                    "first to establish the cached port."
                )
                return False

            # ── Reuse the persistent connection if it's already open on the
            # same port — no open, no sound. Only opens fresh if this is the
            # very first sweep, or a previous sweep tore the connection down
            # after a real failure.
            cls._load_connection_from_registry_locked()
            ser = cls._default_state_conn
            reused = (
                ser is not None
                and getattr(ser, "is_open", False)
                and getattr(ser, "port", None) == port_device
            )

            if not reused:
                try:
                    ser = serial.Serial(port_device, cls.BAUDRATE, timeout=0.05)
                    time.sleep(0.3)   # settle once, up front — not per command
                    if not cls._publish_connection_locked(ser, port_device):
                        ser.close()
                        return False
                except Exception as e:
                    print(f"[DEFAULT STATE] Failed to open cached port {port_device}: {e}")
                    cls._cached_port = None   # cached port no longer trustworthy
                    cls._default_state_conn = None
                    return False

            connection_broke = False
            total_relays = len(relay_off_commands)
            cls._emit_default_progress("start", total_relays)
            if screen is not None and screen.abort_event.is_set():
                cls._emit_default_progress("abort")
                return False
            try:
                for idx, (name, cmd) in enumerate(relay_off_commands):
                    screen = cls._active_screen
                    cls._emit_default_progress("relay_start", idx, total_relays, name)
                    relay_ok = False
                    for attempt in range(1, RELAY_RETRIES + 1):
                        command_ok = cls._send_on_open_conn(ser, cmd, 0x00)
                        if command_ok:
                            relay_ok = True
                            break
                        if attempt < RELAY_RETRIES:
                            time.sleep(0.15)
                    time.sleep(0.15)   # settle delay after every relay, success or fail
                    cls._emit_default_progress("relay_done", idx + 1, total_relays, name, relay_ok)

                    if relay_ok:
                        if consecutive_fail_count:
                            print(f"[DEFAULT STATE] {name} → OFF ✓ (recovered after {consecutive_fail_count} prior failures)")
                        else:
                            print(f"[DEFAULT STATE] {name} → OFF ✓")
                        consecutive_fail_count = 0
                        recent_failed_batch = []
                    else:
                        failed.append(name)
                        consecutive_fail_count += 1
                        recent_failed_batch.append((name, cmd))
                        print(
                            f"[DEFAULT STATE] {name} failed after {RELAY_RETRIES} attempts "
                            f"({consecutive_fail_count} consecutive real failures)"
                        )

                        if consecutive_fail_count >= 5:
                            print(
                                "[DEFAULT STATE] 5 relays failed consecutively even after "
                                "individual retries — pausing sweep to ask operator whether "
                                "to retry or abort."
                            )
                            failed_names = [n for n, _ in recent_failed_batch]
                            cls._emit_default_progress("pause")   # hide progress popup so it can't cover the prompt
                            choice = cls._prompt_relay_reset_retry_or_abort(failed_names)
                            if screen is not None and screen.abort_event.is_set():
                                choice = "abort"

                            if choice == "retry":
                                if _recovery_attempt >= cls.MAX_DEFAULT_RESET_RECONNECT_RETRIES:
                                    retry_exhausted = True
                                    connection_broke = True
                                    cls._last_default_state_error = (
                                        "Junction Box relay reset recovery attempts exhausted after "
                                        f"{_recovery_attempt} reconnect attempt(s)."
                                    )
                                    print(f"[DEFAULT STATE] {cls._last_default_state_error}")
                                    break
                                print(
                                    "[DEFAULT STATE] Operator chose to retry — re-running the "
                                    "ENTIRE default-state sweep from the start (retrying just "
                                    "the failed batch inline didn't hold up, so this restarts "
                                    "clean instead of limping through the rest)."
                                )
                                restart_sweep = True
                                # ── Force a fresh connection on the retry pass. The
                                # persistent connection can still report is_open=True
                                # even after the USB cable was unplugged/replugged —
                                # reusing it silently kept writing into a dead handle,
                                # which is why Retry appeared to do nothing and failed
                                # instantly. Closing it here forces the recursive
                                # set_default_states() call below to open the port fresh.
                                connection_broke = True
                                break
                            else:
                                print(
                                    "[DEFAULT STATE] Operator chose to abort — will call "
                                    "abort_test_internal() directly once _bus_lock is released."
                                )
                                abort_requested = True
                                connection_broke = True
                                break
            except Exception:
                connection_broke = True
                cls._emit_default_progress("abort")
                raise
            finally:
                # Do NOT close on every sweep — only if it just proved
                # unreliable, so the next call is forced to reopen fresh.
                if connection_broke:
                    try:
                        ser.close()
                    except Exception as exc:
                        cls._default_state_conn = ser  # retain ownership; never open a competing handle
                        cls._last_default_state_error = (
                            f"Could not release stale ISTJ handle: {type(exc).__name__}: {exc}"
                        )
                    else:
                        cls._invalidate_connection_locked(
                            "ISTJ junction relay sweep communication failed."
                        )

            # Sweep completed without escalating — this port is proven good,
            # keep the cache in sync so send_and_validate() also benefits.
            # Skip this if we're about to restart or abort: a restart
            # re-establishes it on its own recursive pass, and on abort the
            # port is untrusted anyway (connection_broke was set True, so
            # _default_state_conn is already cleared by the finally above).
            if not restart_sweep and not abort_requested:
                cls._cached_port = port_device

        # ── Operator chose Retry: re-run the whole sweep from scratch, now
        # that _bus_lock has been released (can't recurse while holding it —
        # the lock isn't reentrant). A short settle delay first, matching the
        # gap set_default_states() already gives itself between STEP 1 and
        # STEP 2 elsewhere in this file.
        if restart_sweep:
            attempts_used = cls._recover_default_reset_after_retry(
                failed, _recovery_attempt, "Junction Box relay",
            )
            if attempts_used is None:
                cls._emit_default_progress("end", list(failed))
                cls._log_default_state_diagnostic(cls._last_default_state_error)
                return False
            time.sleep(0.3)
            return cls.set_default_states_jb(_recovery_attempt=attempts_used)

        if retry_exhausted:
            cls._emit_default_progress("end", list(failed))
            cls._log_default_state_diagnostic(cls._last_default_state_error)
            if screen is not None and getattr(screen, "abort_event", None) is not None:
                screen.abort_event.set()
            return False

        # ── Operator chose Abort — go straight to abort_test_internal()
        # instead of just setting abort_event and hoping the raised
        # exception eventually unwinds into cleanup somewhere upstream.
        # _bus_lock is free here, so this is safe to call directly.
        # reset_relays=False: relay comms just proved unreliable, no point
        # re-sweeping them now. Still raise afterward — abort_test_internal()
        # only does cleanup, it doesn't stop execution on its own, so
        # without the raise whatever called set_default_states() (e.g. a
        # test stage function) would keep running against state
        # abort_test_internal() just tore down (test_running=False,
        # buttons re-enabled, config unlocked, etc.).
        if abort_requested:
            cls._emit_default_progress("abort")     # hide popup, operator chose Abort
            screen = cls._active_screen
            if screen is not None:
                try:
                    screen.abort_test_internal(reset_relays=False)
                except Exception as e:
                    print(f"[DEFAULT STATE] abort_test_internal() failed: {e}")
            raise Exception("TEST_ABORTED_BY_USER")

        cls._emit_default_progress("end", list(failed))

        if failed:
            cls._last_default_state_error = (
                "No acknowledgement after retries for relay(s): " + ", ".join(failed)
            )
            print(f"[DEFAULT STATE] Completed with failures: {failed}")
            return False

        cls._last_default_state_error = ""
        print("[DEFAULT STATE] All relays OFF ✓")
        return True
    # ─── Retry helper ─────────────────────────────────────────────────────────
    @classmethod
    def send_with_retry(cls, cmd_func, retries: int = 3) -> bool:
        command_name = getattr(cmd_func, "__name__", "<unknown>")
        command_started = time.monotonic()
        screen = cls._active_screen
        abort_event = getattr(screen, "abort_event", None) if screen is not None else None
        if abort_event is not None and abort_event.is_set():
            print(f"[RELAY RETRY] abort before command={command_name}; no transmission")
            return False
        print(
            f"[RELAY RETRY] command={command_name} attempts={retries} "
            f"start_monotonic={command_started:.6f} thread_id={threading.get_ident()}"
        )
        automatic_serial_retry_used = False

        def serial_retry_flow(current_screen, interrupted_name, automatic_first):
            recover = getattr(current_screen, "_recover_istj_after_retry", None)
            if not callable(recover):
                return "recovery_failed"

            if automatic_first:
                if current_screen.abort_event.is_set():
                    return "abort"
                print(
                    f"[RELAY RECOVERY] Automatic serial Retry started relay={interrupted_name} "
                    f"elapsed_s={time.monotonic()-command_started:.3f} "
                    f"thread_id={threading.get_ident()}"
                )
                outcome = recover(interrupted_name)
                if current_screen.abort_event.is_set():
                    return "abort"
                if outcome == "abort":
                    print("[ISTJ RECOVERY] Returned Abort without an active cancellation; treating as recovery failure")
                    outcome = "recovery_failed"
                if outcome == "retry":
                    print(
                        f"[RELAY RECOVERY] Automatic Retry succeeded relay={interrupted_name} "
                        f"elapsed_s={time.monotonic()-command_started:.3f} "
                        f"thread_id={threading.get_ident()}"
                    )
                    return "retry"
                print(
                    f"[RELAY RECOVERY] Automatic Retry failed relay={interrupted_name} "
                    f"elapsed_s={time.monotonic()-command_started:.3f} "
                    f"thread_id={threading.get_ident()}"
                )

            while not current_screen.abort_event.is_set():
                print(
                    f"[RELAY RECOVERY] Showing operator popup relay={interrupted_name} "
                    f"thread_id={threading.get_ident()}"
                )
                popup_choice = cls._handle_relay_command_failure()
                popup_choice = str(popup_choice or "recovery_failed").strip().lower()
                print(
                    f"[FULL TEST] Popup choice: {popup_choice.upper()} "
                    f"operator_abort_event={current_screen.abort_event.is_set()} "
                    f"thread_id={threading.get_ident()}"
                )
                if current_screen.abort_event.is_set():
                    print(
                        f"[RELAY RECOVERY] Abort received relay={interrupted_name} "
                        f"source={getattr(current_screen, '_abort_source', 'unknown')}"
                    )
                    return "abort"
                if popup_choice == "abort":
                    # The GUI callback is the sole owner that may set the
                    # operator-abort event. A result label alone is not a
                    # cancellation signal if that callback did not run.
                    print("[RELAY RECOVERY] Popup reported Abort without callback cancellation; treating as recovery failure")
                    return "recovery_failed"
                if popup_choice != "retry":
                    print(f"[RELAY RECOVERY] Popup did not return Retry or explicit Abort: {popup_choice!r}")
                    return "recovery_failed"
                print(
                    f"[FULL TEST] Operator abort event: false; [ISTJ RECOVERY] Retry requested; cancellation not requested "
                    f"relay={interrupted_name} "
                    f"thread_id={threading.get_ident()}"
                )
                outcome = recover(interrupted_name)
                if current_screen.abort_event.is_set():
                    return "abort"
                if outcome == "abort":
                    print("[ISTJ RECOVERY] Returned Abort without an active cancellation; returning to popup")
                    outcome = "recovery_failed"
                if outcome == "retry":
                    return "retry"
                print(
                    f"[RELAY RECOVERY] Operator Retry failed relay={interrupted_name}; "
                    "showing popup again"
                )
            return "recovery_failed"

        while True:
            success = False
            for attempt in range(1, retries + 1):
                if abort_event is not None and abort_event.is_set():
                    print(f"[RELAY RETRY] abort before command={command_name} attempt={attempt}")
                    return False
                attempt_started = time.monotonic()
                if cmd_func():
                    success = True
                    print(
                        f"[RELAY ACK] command={command_name} attempt={attempt} "
                        f"acknowledged elapsed_s={time.monotonic()-attempt_started:.3f}"
                    )
                    break
                print(
                    f"[RELAY ACK] command={command_name} attempt={attempt} "
                    f"failed_or_invalid elapsed_s={time.monotonic()-attempt_started:.3f}"
                )
                time.sleep(0.3)

            fname = getattr(cmd_func, "__name__", "") if callable(cmd_func) else ""
            # AFTER
            # ── Auto-track relay state for PSU-reconnect restore ──
            # (covers binary on/off relays AND multi-state relays like
            # S23 local/remote, S28/S31 8ohm/neutral/600ohm)
            try:
                if fname.startswith("set_") and fname != "set_default_states" and success:
                    RelayStateTracker.record_state(fname, cmd_func)
            except Exception:
                pass

            # PSU-loss recovery deliberately returns to the relay that was
            # interrupted only after CH3, ISTJ sync, and saved-state restore.
            # CH1 is the final recovery action, after this relay is ACKed.
            screen = cls._active_screen
            if (success and fname.startswith("set_")
                    and screen is not None
                    and getattr(screen, "_relay_recovery_pending_current_command", False)):
                finish_recovery = getattr(screen, "_finish_recovered_relay_operation", None)
                if callable(finish_recovery) and not finish_recovery():
                    screen.abort_event.set()
                    return False

            if (success and fname.startswith("set_")
                    and screen is not None
                    and getattr(screen, "_relay_recovery_resume_pending", False)
                    and not (abort_event is not None and abort_event.is_set())):
                screen._relay_recovery_resume_pending = False
                print(f"[RELAY RECOVERY] Full Test resumed relay={fname}")

            # ── PROBLEM 1: handled inline inside set_default_states() itself —
            # it retries each relay individually, counts CONSECUTIVE relays that
            # still fail after exhausting their own retries, and escalates
            # immediately at 5. Nothing to do here for that case — this branch
            # would otherwise wait for 5 separate send_with_retry(set_default_states)
            # calls to fail, which never happens in practice (one call already
            # does the full sweep).

            # ── PROBLEM 4: every other relay command (1 failure is enough) ──
            if fname.startswith("set_") and fname != "set_default_states" and not success:
                screen = cls._active_screen

                full_test_recovery = getattr(screen, "_recover_relay_failure", None) if screen is not None else None
                if callable(full_test_recovery):
                    if automatic_serial_retry_used:
                        # This interrupted operation already consumed its one
                        # silent automatic Retry; keep the failure serial-only.
                        choice = serial_retry_flow(screen, fname, automatic_first=False)
                    else:
                        # Full Test independently classifies live PSU/CH3
                        # state. Only its explicit serial-prompt result enters
                        # automatic ISTJ recovery.
                        choice = full_test_recovery(fname)
                        if choice == "prompt":
                            automatic_serial_retry_used = True
                            ready_event = getattr(screen, "_psu_ready_event", None)
                            print(
                                f"[RELAY RECOVERY] PSU recovery already completed: "
                                f"{bool(ready_event is not None and ready_event.is_set())} "
                                f"relay={fname} thread_id={threading.get_ident()}"
                            )
                            choice = serial_retry_flow(screen, fname, automatic_first=True)
                elif cls._psu_seems_down(screen):
                    # Relay failed AND PSU looks unreachable — most likely
                    # cause is the PSU being off/power-cycled, not a relay
                    # bus fault. Offer PSU recovery instead of the generic
                    # relay-failure popup.
                    choice = cls._prompt_psu_recovery_or_abort(fname)
                else:
                    # PSU confirmed alive — genuine relay-comms issue.
                    serial_popup_shown = True
                    choice = cls._handle_relay_command_failure()

                if choice == "retry":
                    if screen is not None:
                        print(f"[RELAY RECOVERY] Interrupted relay retry started relay={fname}")
                    continue  # re-attempt cmd_func from scratch, same as a fresh call

                if choice == "recovery_failed":
                    print(
                        f"[RELAY RECOVERY] Recovery failed without operator Abort; "
                        f"leaving Full Test cancellation clear relay={fname}"
                    )
                    return False

                if screen is None or not screen.abort_event.is_set():
                    print(
                        f"[RELAY RECOVERY] Refusing to convert result={choice!r} into Abort "
                        f"without an active explicit cancellation relay={fname} "
                        f"thread_id={threading.get_ident()}"
                    )
                    return False
                screen._skip_relay_reset_on_abort = True
                if hasattr(screen, "_relay_recovery_resume_pending"):
                    screen._relay_recovery_resume_pending = False
                raise Exception("TEST_ABORTED_BY_USER")

            print(
                f"[RELAY RETRY] command={fname} result={'ACK' if success else 'FAILED'} "
                f"elapsed_s={time.monotonic()-command_started:.3f}"
            )
            return success

    @classmethod
    def _prompt_relay_reset_retry_or_abort(cls, failed_names: list) -> str:
        """
        Called when set_default_states() hits 5 consecutive relay failures.
        Pauses the sweep and asks the operator to retry just the relays that
        failed, or abort the test. Never raises itself — caller (set_default_states)
        decides what to do with the answer.
        """
        screen = cls._active_screen
        if screen is None:
            print(
                "[RELAY WRAPPER] ❌ Escalation triggered but no screen is "
                "registered — cannot pause/prompt. Defaulting to abort."
            )
            return "recovery_failed"

        if getattr(screen, "_relay_error_active", False):
            print("[RELAY WRAPPER] Escalation already active — suppressing duplicate popup.")
            return "abort"

        screen._relay_error_active = True
        screen._skip_relay_reset_on_abort = True

        unique_names = ", ".join(dict.fromkeys(failed_names))  # de-duped, order preserved

        message = (
            "<p style='font-size:11pt;'>Relay communication has been Interrupted"
            f"for: <b>{unique_names}</b>.</p>"
            "<p style='font-size:11pt;'>Possible causes:</p>"
            "<p style='font-size:11pt;'>"
            "&bull; ISTJ CONTROLLER entered Bad Authentication mode.<br>"
            "&bull; USB communication corruption.<br>"
            "&bull; The USB relay cable may have been disconnected."
            "</p>"
            "<p style='font-size:13pt; font-weight:bold; color:#b71c1c;'>Recommended Action:</p>"
            "<p style='font-size:12pt;'>"
            "Check that the ISTJ CONTROLLER / USB cable is firmly connected, then click "
            "<b>Retry</b> to attempt the operation again.<br>"
            "If the cable was actually disconnected, reconnect it first, then Retry.<br>"
            "Click <b>Abort Test</b> to stop the test and restart the application."
            "</p>"
        )

        ack_event = threading.Event()
        choice = {"value": "abort"}

        from PyQt5.QtWidgets import QDialog

        def _on_result(result, popup):
            choice["value"] = "retry" if result == QDialog.Accepted else "abort"
            if choice["value"] == "abort":
                screen.abort_event.set()
            ack_event.set()

        try:
            screen._queue_popup(
                "⚠ Relay Communication Interruption",
                message,
                None, "retry_abort", None,
                callback=_on_result,
            )
        except Exception as e:
            print(f"[RELAY WRAPPER] Failed to queue popup: {e}")
            ack_event.set()

        deadline = time.time() + 600
        while time.time() < deadline:
            if ack_event.wait(timeout=0.5):
                break
            if screen.abort_event.is_set():
                print("[RELAY WRAPPER] Abort already in progress — skipping popup wait.")
                break
        screen._relay_error_active = False

        if choice["value"] != "retry":
            screen.abort_event.set()   # ← ensure this actually stops the test,
                                        #   not just this one raised exception
            return "abort"

        screen._skip_relay_reset_on_abort = False
        return "retry"

    @classmethod
    def send_with_retry_self_test(cls, cmd_func, retries: int = 3) -> bool:
        """
        (docstring unchanged)
        """
        while True:
            success = False
            for _ in range(retries):
                if cmd_func():
                    success = True
                    break
                time.sleep(0.3)

            fname = getattr(cmd_func, "__name__", "") if callable(cmd_func) else ""
            is_relay_cmd = fname.startswith("set_") and fname != "set_default_states"
            screen = cls._active_screen

            if is_relay_cmd and success:
                try:
                    from core.relay_state_tracker import RelayStateTracker as SharedRelayStateTracker
                    SharedRelayStateTracker.record(fname, cmd_func)
                except Exception as exc:
                    print(f"[RELAY TRACKER] Acknowledged command tracking failed for {fname}: {exc}")
            if (is_relay_cmd and success and screen is not None
                    and getattr(screen, "_relay_recovery_pending_current_command", False)):
                finish = getattr(screen, "_finish_recovered_relay_operation", None)
                if callable(finish) and not finish():
                    return False
            if (is_relay_cmd and success and screen is not None
                    and getattr(screen, "_relay_recovery_resume_pending", False)):
                screen._relay_recovery_resume_pending = False
                print(f"[EQUIPMENT RECOVERY] Interrupted operation resumed operation={fname}")

            if is_relay_cmd and not success:
                recover = getattr(screen, "_recover_relay_failure", None) if screen is not None else None
                choice = recover(fname) if callable(recover) else cls._handle_relay_failure_smart(fname)

                while choice == "prompt":
                    choice = cls._handle_relay_command_failure()
                    if choice != "retry":
                        choice = "recovery_failed"
                        break
                    retry_recovery = getattr(screen, "_recover_istj_after_retry", None)
                    choice = retry_recovery(fname) if callable(retry_recovery) else "recovery_failed"
                    if choice == "recovery_failed":
                        choice = "prompt"

                if choice == "retry":
                    if screen is not None:
                        print(f"[ISTJ] Retrying {fname}…")
                    continue

                return False

            return success

    @classmethod
    def _handle_relay_failure_smart(cls, fname: str) -> str:
        """
        Equipment-Self-Test-only recovery. See send_with_retry_self_test()
        for the step order. Returns 'retry' or 'abort'. Never raises itself.
        """
        screen = cls._active_screen
        if screen is None:
            print("[RELAY WRAPPER][SELF TEST] ❌ Relay failure but no screen registered — defaulting to abort.")
            return "abort"

        if getattr(screen, "_relay_error_active", False):
            print("[RELAY WRAPPER][SELF TEST] Escalation already active — suppressing duplicate popup.")
            return "abort"

        screen._relay_error_active = True
        screen._skip_relay_reset_on_abort = True
        screen._psu_ready_event.clear()

        # ── Step 1: try sync() first, no popup yet ────────────────────
        print(f"[RELAY RECOVERY][SELF TEST] {fname} failed — attempting sync() before escalating…")
        if getattr(screen, "instrument_registry", None) is not None:
            initial_sync_status = cls.recover_and_sync_once(
                screen=screen, abort_event=screen.abort_event,
            )
            initial_sync_ok = initial_sync_status in ("SYNC_CONFIRMED", "ALREADY_SYNCED")
        else:
            initial_sync_status = None
            initial_sync_ok = cls.sync()
        if initial_sync_ok:
            print("[RELAY RECOVERY][SELF TEST] sync() succeeded — retrying relay command.")
            screen._relay_error_active = False
            screen._skip_relay_reset_on_abort = False
            screen._psu_ready_event.set()
            return "retry"

        if (initial_sync_status is None and cls._last_sync_rx_empty
                and cls._ch3_is_on(screen)):
            print("[RELAY RECOVERY][SELF TEST] sync() empty reply, CH3 ON — "
                  "board already synced (benign).")
            screen._relay_error_active = False
            screen._skip_relay_reset_on_abort = False
            screen._psu_ready_event.set()
            return "benign"

        # ── Step 2: no response at all — ISTJ USB / PSU CH3 / PSU power ──
        print("[RELAY RECOVERY][SELF TEST] sync() got no response at all.")

        ack_event = threading.Event()
        choice = {"value": "abort"}
        from PyQt5.QtWidgets import QDialog

        def _on_result(result, popup):
            choice["value"] = "retry" if result == QDialog.Accepted else "abort"
            if choice["value"] == "abort":
                screen.abort_event.set()
            ack_event.set()

        try:
            screen._queue_popup(
                "⚠ ISTJ CONTROLLER Not Responding",
                f"The relay command ({fname}) failed, and the ISTJ CONTROLLER "
                "is not responding.\n\n"
                "This usually means one of the following:\n"
                "  • The ISTJ CONTROLLER USB cable has been disconnected.\n"
                "  • PSU Channel 3 (which powers the ISTJ board) has been "
                "turned OFF.\n"
                "  • The PSU itself has been disconnected or powered OFF.\n\n"
                "Please check the ISTJ USB cable and the PSU, then click OK — "
                "PSU Channel 3 will be restored, the ISTJ CONTROLLER will be "
                "re-synced, and the command will be retried automatically.",
                None, "ok", None,
                callback=_on_result,
            )
        except Exception as e:
            print(f"[RELAY WRAPPER][SELF TEST] Failed to queue popup: {e}")
            ack_event.set()

        deadline = time.time() + 600
        while time.time() < deadline:
            if ack_event.wait(timeout=0.5):
                break
            if screen.abort_event.is_set():
                print("[RELAY WRAPPER][SELF TEST] Abort already in progress — skipping popup wait.")
                break

        screen._relay_error_active = False

        if screen.abort_event.is_set() or choice["value"] != "retry":
            screen._psu_ready_event.set()
            return "abort"

        # ── Step 3: is the PSU itself reachable? ──────────────────────
        psu = getattr(screen, "psu", None)
        psu_alive = False
        try:
            if psu is not None and psu.psu_inst is not None:
                with psu.psu_lock:
                    psu.psu_inst.query("*IDN?")
                psu_alive = True
        except Exception:
            psu_alive = False

        if not psu_alive:
            print("[RELAY RECOVERY][SELF TEST] PSU itself is unreachable — asking operator to check it.")
            screen.log_signal.emit(
                f"⚠ PSU unreachable during relay recovery for {fname}", True
            )

            psu_ack_event = threading.Event()

            def _on_psu_ack(result, popup):
                psu_ack_event.set()

            try:
                screen._queue_popup(
                    "⚠ PSU Disconnected",
                    "The PSU (Power Supply) could not be reached.\n\n"
                    "Please check that:\n"
                    "  • The PSU USB cable is firmly connected.\n"
                    "  • The PSU power switch is turned ON.\n"
                    "  • All power cables are properly seated.\n\n"
                    "Click OK once the PSU is connected and powered on — "
                    "reconnection will then be attempted automatically.",
                    None, "ok", None,
                    callback=_on_psu_ack,
                )
            except Exception as e:
                print(f"[RELAY RECOVERY][SELF TEST] Failed to queue PSU popup: {e}")
                psu_ack_event.set()

            deadline = time.time() + 600
            while time.time() < deadline:
                if psu_ack_event.wait(timeout=0.5):
                    break
                if screen.abort_event.is_set():
                    break

            if screen.abort_event.is_set():
                screen._psu_ready_event.set()
                return "abort"

            print("[RELAY RECOVERY][SELF TEST] Operator confirmed PSU checked — attempting PSU reconnect.")
            psu_ok = cls._reconnect_psu_for_relay_recovery_self_test(screen)
            if not psu_ok:
                screen.log_signal.emit(
                    "❌ PSU reconnect failed. Check PSU power/cable and click OK to retry.", True
                )
                screen._psu_ready_event.set()
                return cls._handle_relay_failure_smart(fname)   # loop back to Step 1

        # ── Step 4: restore PSU Channel 3, re-sync, then retry ───────
        print("[RELAY RECOVERY][SELF TEST] Verifying PSU Channel 3 before retry…")
        try:
            if psu is None:
                raise RuntimeError("PSU owner is unavailable")
            ch3_state = str(psu.psu_send_command("OUTP? CH3")).strip().upper()
            ch3_was_off = ch3_state in ("0", "OFF")
            if ch3_state in ("0", "OFF"):
                print("[RELAY RECOVERY][SELF TEST] CH3 is OFF; enabling and verifying…")
                psu.worker_ch3_5v()
                time.sleep(1.0)
                ch3_state = str(psu.psu_send_command("OUTP? CH3")).strip().upper()
                if ch3_state not in ("1", "ON"):
                    raise RuntimeError(f"CH3 ON readback was {ch3_state!r}")
            elif ch3_state in ("1", "ON"):
                print("[RELAY RECOVERY][SELF TEST] CH3 already ON; leaving settings unchanged.")
            else:
                raise RuntimeError(f"CH3 state response was invalid: {ch3_state!r}")
        except Exception as e:
            screen.log_signal.emit(
                f"CH3 state could not be verified during relay recovery; "
                f"not issuing ON or OFF: {e}", True,
            )
            screen._psu_ready_event.set()
            return "abort"

        if getattr(screen, "instrument_registry", None) is not None:
            retry_sync_status = cls.recover_and_sync_once(
                screen=screen, abort_event=screen.abort_event,
            )
            retry_sync_ok = retry_sync_status in ("SYNC_CONFIRMED", "ALREADY_SYNCED")
        else:
            retry_sync_status = None
            retry_sync_ok = cls.sync() or cls._last_sync_rx_empty
        if retry_sync_ok:
            print("[RELAY RECOVERY][SELF TEST] Re-sync succeeded — retrying relay command.")
            # A CH3 power loss resets board relay state. Restore the
            # acknowledged pre-interruption snapshot only on this path; when
            # CH3 remained ON, replaying every saved relay would be redundant.
            # The interrupted command is absent from the tracker until its
            # retry receives an acknowledgement below.
            if ch3_was_off and not screen.abort_event.is_set():
                restore_snapshot = getattr(
                    screen, "_restore_equipment_relay_snapshot", None
                )
                if callable(restore_snapshot) and not restore_snapshot():
                    screen._psu_ready_event.set()
                    return "abort"
            if screen.abort_event.is_set():
                screen._psu_ready_event.set()
                return "abort"
            screen._skip_relay_reset_on_abort = False
            screen._psu_ready_event.set()
            return "retry"

        if screen.abort_event.is_set() or retry_sync_status == "ABORTED":
            screen._psu_ready_event.set()
            return "abort"

        print("[RELAY RECOVERY][SELF TEST] Re-sync still failing — asking operator again.")
        screen._psu_ready_event.set()
        return cls._handle_relay_failure_smart(fname)   # loop back to Step 1
    
    
    @classmethod
    def _ch3_is_on(cls, screen) -> bool:
        """True only if the PSU answers AND reports CH3 ON. Any failure -> False."""
        try:
            psu = getattr(screen, "psu", None)
            if psu is None or psu.psu_inst is None:
                return False
            with psu.psu_lock:
                st = psu.psu_inst.query("OUTP? CH3").strip().upper()
            return st in ("1", "ON")
        except Exception:
            return False

    @classmethod
    def _reconnect_psu_for_relay_recovery_self_test(cls, screen, max_attempts: int = 5, delay: float = 3.0) -> bool:
        """
        Targeted PSU reconnect used only from _handle_relay_failure_smart().
        Reuses the existing ResourceManager and saved resource address; it
        never scans VISA resources or retires another instrument session.
        """
        psu = getattr(screen, "psu", None)
        if psu is None:
            return False

        recovery_lock = getattr(psu, "_reconnect_lock", None)
        if recovery_lock is not None and not recovery_lock.acquire(blocking=False):
            print("[RELAY RECOVERY][SELF TEST] PSU recovery already owns the reconnect lock")
            return False
        ready_event = getattr(psu, "_psu_ready_event", None)
        if ready_event is not None:
            ready_event.clear()

        saved_resource = getattr(psu, "_psu_resource_name", None)
        old = getattr(psu, "psu_inst", None)
        saved_resource = saved_resource or getattr(old, "resource_name", None)
        if not saved_resource:
            print("[RELAY RECOVERY][SELF TEST] No saved PSU address; refusing VISA scan")
            if ready_event is not None:
                ready_event.set()
            if recovery_lock is not None:
                recovery_lock.release()
            return False

        try:
            with psu.psu_lock:
                if old is not None and psu.psu_inst is old:
                    try:
                        old.close()
                    except Exception:
                        pass
                if psu.psu_inst is old:
                    psu.psu_inst = None
            psu._psu_resource_name = saved_resource
            callback = getattr(psu.host, "on_psu_session_disconnected", None)
            if callback is not None:
                callback("PSU relay recovery in progress")
        except Exception:
            pass

        try:
            from psu.psu_helpers import find_psu_specific
            for attempt in range(1, max_attempts + 1):
                if screen.abort_event.is_set():
                    return False
                print(f"[RELAY RECOVERY][SELF TEST] Targeted PSU attempt {attempt}/{max_attempts}…")
                time.sleep(delay)
                candidate = None
                try:
                    candidate = find_psu_specific(saved_resource, psu)
                    if candidate is None:
                        continue
                    psu.psu_inst = candidate
                    psu._psu_resource_name = getattr(candidate, "resource_name", saved_resource)
                    psu._safe_set_remote()
                    psu._publish_session()
                    psu._psu_error_handled = False
                    psu._disconnect_in_progress = False
                    try:
                        from psu.psu_automation import PSULifecycleState
                        psu.lifecycle_state = PSULifecycleState.READY
                    except Exception:
                        pass
                    print(f"[RELAY RECOVERY][SELF TEST] PSU reconnected at {saved_resource}")
                    return True
                except Exception as exc:
                    print(f"[RELAY RECOVERY][SELF TEST] Targeted PSU attempt {attempt} failed: {exc}")
                    if candidate is not None:
                        try:
                            with psu.psu_lock:
                                candidate.close()
                        except Exception:
                            pass
                    psu.psu_inst = None
                    callback = getattr(psu.host, "on_psu_session_disconnected", None)
                    if callback is not None:
                        callback(f"PSU targeted recovery failed: {exc}")
            return False
        finally:
            if ready_event is not None:
                ready_event.set()
            if recovery_lock is not None:
                recovery_lock.release()

    @classmethod
    def _psu_seems_down(cls, screen) -> bool:
        """
        Check only the live authoritative PSU session. Relay failures,
        recovery flags and a cleared readiness event do not prove PSU loss.
        """
        if screen is None:
            return False
        worker = getattr(screen, "_psu_reconnect_thread", None)
        if (getattr(screen, "_reconnect_in_progress", False)
                and worker is not None and worker.is_alive()):
            return True  # a PSU reconnect worker is genuinely active
        try:
            transaction = getattr(screen, "_psu_transaction", None)
            if callable(transaction):
                identity = transaction(lambda inst: inst.query("*IDN?"))
            else:
                owner = getattr(screen, "psu_owner", None)
                inst = getattr(owner, "psu_inst", None) if owner is not None else None
                lock = getattr(owner, "psu_lock", None) if owner is not None else None
                if inst is None:
                    psu = getattr(screen, "psu", None)
                    inst = getattr(psu, "psu_inst", None) if psu is not None else None
                if inst is None:
                    inst = getattr(screen, "psu_inst", None)
                if inst is None:
                    return True
                lock = lock or getattr(screen, "psu_lock", None)
                if lock is None:
                    return True
                with lock:
                    identity = inst.query("*IDN?")
            return not bool(str(identity).strip())
        except Exception:
            return True

    @classmethod
    def _prompt_psu_recovery_or_abort(cls, fname: str) -> str:
        """
        Relay command failed AND the PSU appears unreachable. Pause the test
        and ask the operator to either continue with PSU recovery or abort.
        Recovery does not start a second reconnect thread — the PSU listener
        already detects the disconnect independently and drives
        _background_reconnect() on its own; we just wait on the same event
        it clears/sets, with a defensive fallback only if recovery somehow
        hasn't started yet.
        """
        screen = cls._active_screen
        if screen is None:
            print("[RELAY WRAPPER] ❌ PSU-related relay failure but no screen registered — defaulting to abort.")
            return "abort"

        if getattr(screen, "_relay_error_active", False):
            print("[RELAY WRAPPER] Escalation already active — suppressing duplicate popup.")
            return "abort"

        screen._relay_error_active = True
        screen._skip_relay_reset_on_abort = True

        ack_event = threading.Event()
        choice = {"value": "abort"}

        from PyQt5.QtWidgets import QDialog

        def _on_result(result, popup):
            choice["value"] = "recover" if result == QDialog.Accepted else "abort"
            ack_event.set()

        try:
            screen._queue_popup(
                "⚠ Relay Failed — PSU Unreachable",
                f"The relay command ({fname}) failed, and the PSU could not be reached.\n\n"
                "This usually means:\n"
                "  • The PSU has been turned OFF\n"
                "  • A power fluctuation or cable disconnect occurred\n\n"
                "Click YES to recover the PSU and resume the test automatically,\n"
                "or NO to abort the test.",
                None, "yes_no", None,
                callback=_on_result,
            )
        except Exception as e:
            print(f"[RELAY WRAPPER] Failed to queue popup: {e}")
            ack_event.set()

        # after
        deadline = time.time() + 600
        while time.time() < deadline:
            if ack_event.wait(timeout=0.5):
                break
            if screen.abort_event.is_set():
                print("[RELAY WRAPPER] Abort already in progress — skipping popup wait.")
                break
        screen._relay_error_active = False

        if choice["value"] != "recover":
            return "abort"

        # Start the existing reconnect mechanism if no live owner exists.
        # Decide this from worker ownership, never from the readiness event
        # alone; the event may be stale or may have been cleared by another
        # operation.
        worker = getattr(screen, "_psu_reconnect_thread", None)
        worker_alive = bool(worker is not None and worker.is_alive())
        recovery_active = bool(getattr(screen, "_reconnect_in_progress", False) and worker_alive)
        if not recovery_active:
            screen._psu_ready_event.clear()
            starter = getattr(screen, "_start_psu_reconnect_once", None)
            if callable(starter):
                worker = starter()
            else:
                start_lock = getattr(screen, "_psu_reconnect_start_lock", None)
                if start_lock is None:
                    start_lock = screen._psu_reconnect_start_lock = threading.Lock()
                with start_lock:
                    worker = getattr(screen, "_psu_reconnect_thread", None)
                    if worker is None or not worker.is_alive():
                        screen._psu_error_handled = True
                        worker = threading.Thread(
                            target=screen._background_reconnect,
                            daemon=True,
                            name="PSU-reconnect-from-relay",
                        )
                        screen._psu_reconnect_thread = worker
                        worker.start()
            if worker is None:
                screen._psu_ready_event.set()
                screen.abort_event.set()
                return "abort"

        print("[RELAY WRAPPER] Waiting for PSU recovery before retrying relay")
        recovery_deadline = time.monotonic() + 300
        while not screen._psu_ready_event.wait(timeout=0.2):
            if screen.abort_event.is_set():
                print("[RELAY WRAPPER] Abort released PSU recovery wait.")
                return "abort"
            if time.monotonic() >= recovery_deadline:
                print("[RELAY WRAPPER] PSU recovery timed out; aborting relay retry.")
                screen.abort_event.set()
                screen._skip_relay_reset_on_abort = True
                return "abort"

        if screen.abort_event.is_set() or initial_sync_status == "ABORTED":
            return "abort"

        print(f"[RELAY WRAPPER] PSU recovered; retrying {fname}")
        screen._skip_relay_reset_on_abort = False
        return "retry"

    @classmethod
    def _handle_relay_command_failure(cls) -> str:
        """Returns 'retry' or 'abort' — does not raise itself."""
        return cls._prompt_retry_or_abort(
            title="⚠ Relay Communication Interruption",
            message=(
                "ISTJ relay serial communication was interrupted or its COM port is unavailable.\n\n"
                "Possible causes:\n"
                "The ISTJ CONTROLLER USB/COM connection may be unavailable.\n"
                "Another application may be holding the COM port.\n"
                "The relay controller may have stopped acknowledging commands."
            ),
        )

    @classmethod
    def _prompt_retry_or_abort(cls, title: str, message: str) -> str:
        """
        Pure relay-comms failure (PSU confirmed alive). Pause the test on the
        same event check_abort() waits on, ask the operator to retry the
        failed relay command or abort. Returns 'retry' / 'abort' and never
        raises — the caller decides what to do with the answer.
        """
        screen = cls._active_screen
        if screen is None:
            print(
                "[RELAY WRAPPER] ❌ Escalation triggered but no screen is "
                "registered — cannot pause/prompt. Defaulting to abort."
            )
            return "recovery_failed"

        if getattr(screen, "_relay_error_active", False):
            print("[RELAY WRAPPER] Escalation already active — suppressing duplicate popup.")
            return "recovery_failed"

        screen._relay_error_active = True
        screen._skip_relay_reset_on_abort = True
        # Keep serial-popup gating independent from PSU reconnection readiness.
        relay_ready = getattr(screen, "_relay_ready_event", None)
        if relay_ready is None:
            relay_ready = threading.Event()
            relay_ready.set()
            screen._relay_ready_event = relay_ready
        relay_ready.clear()

        ack_event = threading.Event()
        choice = {"value": "recovery_failed"}

        from PyQt5.QtWidgets import QDialog

        def _on_result(result, popup):
            choice["value"] = "retry" if result == QDialog.Accepted else "abort"
            print(f"[FULL TEST] Popup choice: {choice['value'].upper()}")
            if choice["value"] == "abort":
                screen._abort_source = "Relay Communication popup Abort"
                screen.abort_event.set()
                relay_ready.set()
            ack_event.set()

        try:
            screen._queue_popup(
                title,
                message + "\n\nClick Retry to retry this relay command, Abort to stop the test.",
                None, "retry_abort", None,
                callback=_on_result,
            )
        except Exception as e:
            print(f"[RELAY WRAPPER] Failed to queue popup: {e}")
            choice["value"] = "recovery_failed"
            ack_event.set()

        # after
        deadline = time.time() + 600
        while time.time() < deadline:
            if ack_event.wait(timeout=0.5):
                break
            if screen.abort_event.is_set():
                print("[RELAY WRAPPER] Abort already in progress — skipping popup wait.")
                break
        screen._relay_error_active = False
        if choice["value"] == "retry":
            screen._skip_relay_reset_on_abort = False  # comms just proved to work again

        relay_ready.set()  # release test flow; leave PSU readiness untouched
        return choice["value"]

    @classmethod
    def _escalate(cls, title: str, message: str):
        """
        Shared escalation path for Problems 1 & 4:
        pause the test, show the existing OperatorInfoPopup (via the screen's
        existing thread-safe popup queue), then stop test progression.
        Since relay comms are already failing, cleanup on abort must skip
        set_default_states() — flagged via _skip_relay_reset_on_abort.
        """
        screen = cls._active_screen
        if screen is None:
            # Loud on purpose — a silent return here means an operator never
            # sees a real hardware failure. If you see this in the console,
            # register_screen() was never called for the screen that's
            # actually running this test (check that start_test() on that
            # specific screen calls STM32RelayController.register_screen(self)).
            print(
                "[RELAY WRAPPER] ❌ Escalation triggered but no screen is "
                "registered — popup CANNOT be shown. Call "
                "STM32RelayController.register_screen(self) from this "
                "screen's start_test()."
            )
            return
        if getattr(screen, "_relay_error_active", False):
            print("[RELAY WRAPPER] Escalation already active — suppressing duplicate popup.")
            return  # already paused / already showing a popup for this failure

        screen._relay_error_active = True
        screen._skip_relay_reset_on_abort = True

        # after
        ack_event = threading.Event()

        def _on_ok(result, popup):
            ack_event.set()

        try:
            screen._queue_popup(title, message, None, "ok", None, callback=_on_ok)
        except Exception as e:
            print(f"[RELAY WRAPPER] Failed to queue popup: {e}")
            ack_event.set()

        # Poll instead of a flat 600s wait — bail immediately if the screen is
        # already aborting (e.g. Force Close), so we never block the shutdown
        # path waiting for a popup click that will never come.
        deadline = time.time() + 600
        while time.time() < deadline:
            if ack_event.wait(timeout=0.5):
                break
            if screen.abort_event.is_set():
                print("[RELAY WRAPPER] Abort already in progress — skipping popup wait.")
                break

        raise Exception("TEST_ABORTED_BY_USER")

    # ======================
    # S23 (LOCAL / REMOTE)
    # CMD = 0x76
    # ======================
    @classmethod
    def set_s23_local(cls):
        return cls.send_and_validate(0x76, 0x00)

    @classmethod
    def set_s23_remote(cls):
        return cls.send_and_validate(0x76, 0x01)

    # ======================
    # S31 (LOAD)
    # CMD = 0x7E
    # ======================
    @classmethod
    def set_s31_8ohm(cls):
        return cls.send_and_validate(0x7E, 0x01)

    @classmethod
    def set_s31_neutral(cls):
        return cls.send_and_validate(0x7E, 0x00)

    @classmethod
    def set_s31_600ohm(cls):
        return cls.send_and_validate(0x7E, 0x02)
    
        # ======================
    # J13
    # CMD = 0x1D
    # ======================
    @classmethod
    def set_j13_off(cls):
        return cls.send_and_validate(0x1D, 0x00)

    @classmethod
    def set_j13_on(cls):
        return cls.send_and_validate(0x1D, 0x01)

    # ======================
    # J14
    # CMD = 0x1E
    # ======================
    @classmethod
    def set_j14_off(cls):
        return cls.send_and_validate(0x1E, 0x00)

    @classmethod
    def set_j14_on(cls):
        return cls.send_and_validate(0x1E, 0x01)

    # ======================
    # J15
    # CMD = 0x1F
    # ======================
    @classmethod
    def set_j15_off(cls):
        return cls.send_and_validate(0x1F, 0x00)

    @classmethod
    def set_j15_on(cls):
        return cls.send_and_validate(0x1F, 0x01)

    # ======================
    # J16
    # CMD = 0x20
    # ======================
    @classmethod
    def set_j16_off(cls):
        return cls.send_and_validate(0x20, 0x00)

    @classmethod
    def set_j16_on(cls):
        return cls.send_and_validate(0x20, 0x01)

    # # ======================
    # # J28
    # # CMD = 0x2C
    # # ======================
    # @classmethod
    # def set_j28_off(cls):
    #     return cls.send_and_validate(0x2C, 0x00)

    # @classmethod
    # def set_j28_on(cls):
    #     return cls.send_and_validate(0x2C, 0x01)

    # ======================
    # J29
    # CMD = 0x2D
    # ======================
    @classmethod
    def set_j29_off(cls):
        return cls.send_and_validate(0x2D, 0x00)

    @classmethod
    def set_j29_on(cls):
        return cls.send_and_validate(0x2D, 0x01)

    # ======================
    # S25
    # CMD = 0x78
    # ======================
    @classmethod
    def set_s25_off(cls):
        return cls.send_and_validate(0x78, 0x00)

    @classmethod
    def set_s25_on(cls):
        return cls.send_and_validate(0x78, 0x01)

    # ======================
    # S30
    # CMD = 0x7D
    # ======================
    @classmethod
    def set_s30_off(cls):
        return cls.send_and_validate(0x7D, 0x00)

    @classmethod
    def set_s30_on(cls):
        return cls.send_and_validate(0x7D, 0x01)

    # ======================
    # S32
    # CMD = 0x7F
    # ======================
    @classmethod
    def set_s32_off(cls):
        return cls.send_and_validate(0x7F, 0x00)

    @classmethod
    def set_s32_on(cls):
        return cls.send_and_validate(0x7F, 0x01)

    # ======================
    # J27
    # CMD = 0x2B
    # ======================
    @classmethod
    def set_j27_off(cls):
        return cls.send_and_validate(0x2B, 0x00)

    @classmethod
    def set_j27_on(cls):
        return cls.send_and_validate(0x2B, 0x01)

    # ======================
    # S24
    # CMD = 0x77
    # ======================
    @classmethod
    def set_s24_off(cls):
        return cls.send_and_validate(0x77, 0x00)

    @classmethod
    def set_s24_on(cls):
        return cls.send_and_validate(0x77, 0x01)
    
    # ======================
    # J30
    # CMD = 0x2E
    # ======================
    @classmethod
    def set_j30_off(cls):
        return cls.send_and_validate(0x2E, 0x00)
    @classmethod
    def set_j30_on(cls):
        return cls.send_and_validate(0x2E, 0x01)


    # ======================
    # J31
    # CMD = 0x2F
    # ======================
    @classmethod
    def set_j31_off(cls):
        return cls.send_and_validate(0x2F, 0x00)

    @classmethod
    def set_j31_on(cls):
        return cls.send_and_validate(0x2F, 0x01)

    # ======================
    # J32
    # CMD = 0x30
    # ======================
    @classmethod
    def set_j32_off(cls):
        return cls.send_and_validate(0x30, 0x00)
    @classmethod
    def set_j32_on(cls):
        return cls.send_and_validate(0x30, 0x01)


    # ======================
    # J33
    # CMD = 0x31
    # ======================
    @classmethod
    def set_j33_off(cls):
        return cls.send_and_validate(0x31, 0x00)

    @classmethod
    def set_j33_on(cls):
        return cls.send_and_validate(0x31, 0x01)

    # ======================
    # J34
    # CMD = 0x32
    # ======================
    @classmethod
    def set_j34_off(cls):
        return cls.send_and_validate(0x32, 0x00)
    @classmethod
    def set_j34_on(cls):
        return cls.send_and_validate(0x32, 0x01)


    # ======================
    # J36
    # CMD = 0x34
    # ======================
    @classmethod
    def set_j36_off(cls):
        return cls.send_and_validate(0x34, 0x00)
    @classmethod
    def set_j36_on(cls):
        return cls.send_and_validate(0x34, 0x01)
    
    # ======================
    # J37
    # CMD = 0x35
    # ======================
    @classmethod
    def set_j37_off(cls):
        return cls.send_and_validate(0x35, 0x00)
    @classmethod
    def set_j37_on(cls):
        return cls.send_and_validate(0x35, 0x01)


    # ======================
    # J38
    # CMD = 0x36
    # ======================
    @classmethod
    def set_j38_off(cls):
        return cls.send_and_validate(0x36, 0x00)

    @classmethod
    def set_j38_on(cls):
        return cls.send_and_validate(0x36, 0x01)

    # ======================
    # J39
    # CMD = 0x37
    # ======================
    @classmethod
    def set_j39_off(cls):
        return cls.send_and_validate(0x37, 0x00)
    @classmethod
    def set_j39_on(cls):
        return cls.send_and_validate(0x37, 0x01)


    # ======================
    # J40
    # CMD = 0x38
    # ======================
    @classmethod
    def set_j40_off(cls):
        return cls.send_and_validate(0x38, 0x00)
    @classmethod
    def set_j40_on(cls):
        return cls.send_and_validate(0x38, 0x01)


    # ======================
    # J41
    # CMD = 0x39
    # ======================
    @classmethod
    def set_j41_off(cls):
        return cls.send_and_validate(0x39, 0x00)
    @classmethod
    def set_j41_on(cls):
        return cls.send_and_validate(0x39, 0x01)


    # ======================
    # J42
    # CMD = 0x3A
    # ======================
    @classmethod
    def set_j42_off(cls):
        return cls.send_and_validate(0x3A, 0x00)
    @classmethod
    def set_j42_on(cls):
        return cls.send_and_validate(0x3A, 0x01)
    
    # ======================
    # J43
    # CMD = 0x3B
    # ======================
    @classmethod
    def set_j43_off(cls):
        return cls.send_and_validate(0x3B, 0x00)
    @classmethod
    def set_j43_on(cls):
        return cls.send_and_validate(0x3B, 0x01)
    
    # ======================
    # J44
    # CMD = 0x3C
    # ======================
    @classmethod
    def set_j44_off(cls):
        return cls.send_and_validate(0x3C, 0x00)
    @classmethod
    def set_j44_on(cls):
        return cls.send_and_validate(0x3C, 0x01)
    
    # ======================
    # J45
    # CMD = 0x3D
    # ======================
    @classmethod
    def set_j45_off(cls):
        return cls.send_and_validate(0x3D, 0x00)
    @classmethod
    def set_j45_on(cls):
        return cls.send_and_validate(0x3D, 0x01)
    
    # ======================
    # J46
    # CMD = 0x3E
    # ======================
    @classmethod
    def set_j46_off(cls):
        return cls.send_and_validate(0x3E, 0x00)
    @classmethod
    def set_j46_on(cls):
        return cls.send_and_validate(0x3E, 0x01)
    
    # ======================
    # J47
    # CMD = 0x3F
    # ======================
    @classmethod
    def set_j47_off(cls):
        return cls.send_and_validate(0x3F, 0x00)
    @classmethod
    def set_j47_on(cls):
        return cls.send_and_validate(0x3F, 0x01)
    
    # ======================
    # J48
    # CMD = 0x40
    # ======================
    @classmethod
    def set_j48_off(cls):
        return cls.send_and_validate(0x40, 0x00)
    @classmethod
    def set_j48_on(cls):
        return cls.send_and_validate(0x40, 0x01)
    
    
    
    
    # ======================
    # J49
    # CMD = 0x41
    # ======================
    @classmethod
    def set_j49_off(cls):
        return cls.send_and_validate(0x41, 0x00)

    @classmethod
    def set_j49_on(cls):
        return cls.send_and_validate(0x41, 0x01)

    # ======================
    # J51
    # CMD = 0x43
    # ======================
    @classmethod
    def set_j51_off(cls):
        return cls.send_and_validate(0x43, 0x00)

    @classmethod
    def set_j51_on(cls):
        return cls.send_and_validate(0x43, 0x01)

    # ======================
    # J52
    # CMD = 0x44
    # ======================
    @classmethod
    def set_j52_off(cls):
        return cls.send_and_validate(0x44, 0x00)
    @classmethod
    def set_j52_on(cls):
        return cls.send_and_validate(0x44, 0x01)


    # ======================
    # J53
    # CMD = 0x45
    # ======================
    @classmethod
    def set_j53_off(cls):
        return cls.send_and_validate(0x45, 0x00)
    @classmethod
    def set_j53_on(cls):
        return cls.send_and_validate(0x45, 0x01)


    # ======================
    # J54
    # CMD = 0x46
    # ======================
    @classmethod
    def set_j54_off(cls):
        return cls.send_and_validate(0x46, 0x00)
    @classmethod
    def set_j54_on(cls):
        return cls.send_and_validate(0x46, 0x01)
    
    # ======================
    # S26
    # CMD = 0x79
    # ======================
    @classmethod
    def set_s26_off(cls):
        return cls.send_and_validate(0x79, 0x00)

    @classmethod
    def set_s26_on(cls):
        return cls.send_and_validate(0x79, 0x01)


    # ======================
    # S33
    # CMD = 0x80
    # ======================
    @classmethod
    def set_s33_off(cls):
        return cls.send_and_validate(0x80, 0x00)

    @classmethod
    def set_s33_on(cls):
        return cls.send_and_validate(0x80, 0x01)


    # ======================
    # S34
    # CMD = 0x81
    # ======================
    @classmethod
    def set_s34_off(cls):
        return cls.send_and_validate(0x81, 0x00)

    @classmethod
    def set_s34_on(cls):
        return cls.send_and_validate(0x81, 0x01)
    
    # =========================================================================
    # HANDSHAKE / SYSTEM
    # =========================================================================
 
    # Sync   TX: 02 35 02 FF 00 98 03 0D   RX: 02 35 02 FF 01 F3 03 0D
    @classmethod
    def sync(cls, expected_generation=None) -> bool:
        """
        Sync   TX: 02 35 02 FF 00 98 03 0D   RX: 02 35 02 FF 01 F3 03 0D

        Reuses the persistent connection if it's already open on the cached
        port — just re-sends the sync frame on it, no new open. Only opens
        fresh if there's no live connection yet, or the reused one just failed.
        """
        # A no-port/open/transport failure must never inherit an empty-sync
        # marker from an earlier transaction and be mistaken for ALREADY_SYNCED.
        cls._last_sync_rx_empty = False
        cls._last_sync_error = ""
        tx = bytearray([0x02, 0x35, 0x02, 0xFF, 0x00, 0x98, 0x03, 0x0D])

        def _validate_sync(rx: bytes) -> bool:
            if len(rx) != 8:
                return False
            start, slave, length, rc, rst, rcrc, end, eof = rx
            if (start != 0x02 or slave != 0x35 or length != 0x02 or
                    rc != 0xFF or rst != 0x01 or end != 0x03 or eof != 0x0D):
                return False
            return cls.crc8([start, slave, length, rc, rst, end, eof]) == rcrc

        def _try_port(port_device: str) -> bool:
            try:
                ser = serial.Serial(port_device, cls.BAUDRATE, timeout=0.05)
                print(f"[ISTJ SYNC] Serial session availability checked port={port_device} open={bool(getattr(ser, 'is_open', False))}")
                ser.reset_input_buffer()
                print(f"[ISTJ SYNC] SYNC command transmission started port={port_device}")
                ser.write(tx)
                print(f"[ISTJ SYNC TX] Actual command/frame transmitted port={port_device} frame={tx.hex(' ')}")
                time.sleep(0.4)
                rx = cls._read_exact_frame(ser, 8)
                print(f"[ISTJ SYNC RX] Response received port={port_device} bytes={rx.hex(' ') if rx else '<empty>'}")
                cls._last_sync_rx_empty = (len(rx) == 0)
                if not _validate_sync(rx):
                    if cls._last_sync_rx_empty:
                        if not cls._publish_connection_locked(ser, port_device, expected_generation):
                            raise RuntimeError(cls._last_default_state_error or "Could not publish ISTJ session")
                        cls._last_sync_error = ""
                        print(f"[ISTJ SYNC] ALREADY_SYNCED port={port_device}")
                        return False
                    cls._last_sync_error = (
                        f"Invalid sync response from {port_device}: "
                        f"{rx.hex(' ') if rx else '<empty response>'}"
                    )
                    ser.close()
                    return False
                if not cls._publish_connection_locked(ser, port_device, expected_generation):
                    raise RuntimeError(cls._last_default_state_error or "Could not publish ISTJ session")
                cls._last_sync_error = ""
                print(f"[ISTJ SYNC] COM connection recovered and SYNC confirmed port={port_device}")
                return True
            except Exception as exc:
                # Real transport/open failure — this is not the "empty
                # reply from a known-good port" case, so don't leave a
                # stale True from a previous call lying around.
                cls._last_sync_rx_empty = False
                cls._last_sync_error = f"{type(exc).__name__}: {exc}"
                print(f"[ISTJ SYNC] Transmission failed port={port_device} error={type(exc).__name__}: {exc}")
                return False

        with cls._bus_lock:
            cls._load_connection_from_registry_locked()
            # ── Reuse the persistent connection if it's already open — just
            # re-send the sync frame on it, don't open a second handle. ──
            ser = cls._default_state_conn
            if (cls._cached_port is not None and ser is not None
                    and getattr(ser, "is_open", False)
                    and getattr(ser, "port", None) == cls._cached_port):
                try:
                    print(f"[ISTJ SYNC] Serial session availability checked port={cls._cached_port} open=True")
                    ser.reset_input_buffer()
                    print(f"[ISTJ SYNC] SYNC command transmission started port={cls._cached_port}")
                    ser.write(tx)
                    print(f"[ISTJ SYNC TX] Actual command/frame transmitted port={cls._cached_port} frame={tx.hex(' ')}")
                    time.sleep(0.4)
                    rx = cls._read_exact_frame(ser, 8)
                    print(f"[ISTJ SYNC RX] Response received port={cls._cached_port} bytes={rx.hex(' ') if rx else '<empty>'}")
                    cls._last_sync_rx_empty = (len(rx) == 0)
                    if _validate_sync(rx):
                        if not cls._publish_connection_locked(ser, cls._cached_port, expected_generation):
                            raise RuntimeError(cls._last_default_state_error or "Could not publish ISTJ session")
                        cls._last_sync_error = ""
                        return True
                    if cls._last_sync_rx_empty:
                        # Zero-byte reply on a port we already trust: the
                        # controller is alive and pre-synced, it just didn't
                        # re-ACK this probe. Keep the port for the independent
                        # get_device_info() readiness probe; an empty reply
                        # alone is not enough to authorize relay operations.
                        if not cls._publish_connection_locked(ser, cls._cached_port, expected_generation):
                            raise RuntimeError(cls._last_default_state_error or "Could not publish ISTJ session")
                        cls._last_sync_error = ""
                        print(f"[ISTJ SYNC] ALREADY_SYNCED port={cls._cached_port}")
                        return False
                    cls._last_sync_error = (
                        f"Invalid sync response on cached port {cls._cached_port}: "
                        f"{rx.hex(' ') if rx else '<empty response>'}"
                    )
                except Exception as exc:
                    cls._last_sync_rx_empty = False
                    cls._last_sync_error = f"{type(exc).__name__}: {exc}"
                    print(f"[ISTJ SYNC] Transmission failed port={cls._cached_port} error={type(exc).__name__}: {exc}")
                # Reused connection failed for a real reason (garbage reply
                # or transport exception) — stop trusting it, fall through.
                try:
                    ser.close()
                except Exception:
                    pass
                cls._default_state_conn = None
                cls._cached_port = None

            if cls._cached_port is not None:
                if _try_port(cls._cached_port):
                    return True
                if cls._last_sync_rx_empty:
                    # Same case as above but via the non-reused fast path:
                    # cached port answered with zero bytes. Keep trusting
                    # it instead of forcing a full USB rescan.
                    return False
                cls._cached_port = None

            for port in cls._get_stm32_ports():
                if _try_port(port.device):
                    cls._cached_port = port.device
                    return True
                if cls._last_sync_rx_empty:
                    cls._cached_port = port.device
                    return False
            if not cls._last_sync_error:
                cls._last_sync_error = "No ISTJ COM port returned a valid synchronization response."
            print(f"[ISTJ SYNC] Controller unavailable before transmission: {cls._last_sync_error}")
            return False
 
    # Unsync TX: 02 35 02 FF E0 56 03 0D   RX: 02 35 02 FF E1 3D 03 0D
    @classmethod
    def unsync(cls) -> bool:
        """
        Unsync TX: 02 35 02 FF E0 56 03 0D   RX: 02 35 02 FF E1 3D 03 0D

        Reuses the persistent connection if open, then actually closes it.
        """
        tx = bytearray([0x02, 0x35, 0x02, 0xFF, 0xE0, 0x56, 0x03, 0x0D])

        with cls._bus_lock:
            ser = cls._default_state_conn
            reused = (
                ser is not None
                and getattr(ser, "is_open", False)
                and getattr(ser, "port", None) == cls._cached_port
            )

            if reused:
                result = False
                try:
                    ser.reset_input_buffer()
                    ser.write(tx)
                    time.sleep(0.4)
                    rx = cls._read_exact_frame(ser, 8)
                    if len(rx) == 8:
                        start, slave, length, rc, rst, rcrc, end, eof = rx
                        if (start == 0x02 and slave == 0x35 and length == 0x02 and
                                rc == 0xFF and rst == 0xE1 and end == 0x03 and eof == 0x0D and
                                cls.crc8([start, slave, length, rc, rst, end, eof]) == rcrc):
                            result = True
                except Exception:
                    result = False

                try:
                    ser.close()
                except Exception:
                    pass
                cls._default_state_conn = None
                return result

            return cls._send_raw_and_check(tx, expected_cmd=0xFF, expected_state=0xE1)
 
    # @classmethod
    # def set_default_states(cls) -> bool:

    #     relay_off_commands = [
    #     # ── Priority group: turn these off FIRST ──
    #     ("J29", 0x2D), ("J26", 0x2A), ("J23", 0x27),
    #     ("J18", 0x22), ("J19", 0x23), ("J20", 0x24), ("J21", 0x25), ("J22", 0x26),
    #     ("J07", 0x17), ("J08", 0x18), ("J09", 0x19), ("J10", 0x1A), ("J11", 0x1B),
    #     ("J27", 0x2B), ("J24", 0x28),
    #     ("S01", 0x60), ("S02", 0x61), ("S03", 0x62), ("S04", 0x63),
    #     ("S05", 0x64), ("S06", 0x65), ("S07", 0x66), ("S08", 0x67),
    #     ("S09", 0x68), ("S10", 0x69), ("S11", 0x6A), ("S12", 0x6B),
    #     ("S13", 0x6C), ("S14", 0x6D), ("S15", 0x6E), ("S16", 0x6F),
    #     ("S17", 0x70), ("S18", 0x71), ("S19", 0x72),

    #     # ── Remaining relays ──
    #     ("S21", 0x74), ("S22", 0x75), ("S23", 0x76), ("S24", 0x77), ("S25", 0x78),
    #     ("S26", 0x79), ("S27", 0x7A), ("S28", 0x7B), ("S29", 0x7C),
    #     ("S30", 0x7D), ("S31", 0x7E), ("S32", 0x7F), ("S33", 0x80),
    #     ("S34", 0x81), ("S35", 0x82), ("S36", 0x83),
    #     ("J12", 0x1C), ("J13", 0x1D), ("J14", 0x1E), ("J15", 0x1F),
    #     ("J16", 0x20), ("J30", 0x2E), ("J31", 0x2F), ("J32", 0x30),
    #     ("J33", 0x31), ("J34", 0x32), ("J35", 0x33), ("J36", 0x34),
    #     ("J37", 0x35), ("J38", 0x36), ("J39", 0x37), ("J40", 0x38),
    #     ("J41", 0x39), ("J42", 0x3A), ("J43", 0x3B), ("J44", 0x3C),
    #     ("J45", 0x3D), ("J46", 0x3E), ("J47", 0x3F), ("J48", 0x40),
    #     ("J49", 0x41), ("J50", 0x42), ("J51", 0x43), ("J52", 0x44),
    #     ("J53", 0x45), ("J54", 0x46),
    #     ("J67", 0x53), ("J68", 0x54),
    #     ("J70", 0x56), ("J71", 0x57),
    # ]
 
    #     if not cls._get_stm32_ports():
    #         print("[DEFAULT STATE] No ISTJ CONTROLLER port found for relay reset")
    #         return False

    #     failed = []
    #     consecutive_fail_count = 0
    #     RELAY_RETRIES = 3   # per-relay retries — one flaky send shouldn't count as a failure

    #     for name, cmd in relay_off_commands:
    #         relay_ok = False
    #         for attempt in range(1, RELAY_RETRIES + 1):
    #             if cls.send_and_validate(cmd, 0x00):
    #                 relay_ok = True
    #                 break
    #             if attempt < RELAY_RETRIES:
    #                 time.sleep(0.15)

    #         if relay_ok:
    #             if consecutive_fail_count:
    #                 print(f"[DEFAULT STATE] {name} → OFF ✓ (recovered after {consecutive_fail_count} prior failures)")
    #             else:
    #                 print(f"[DEFAULT STATE] {name} → OFF ✓")
    #             consecutive_fail_count = 0
    #         else:
    #             # Only counts as a real failure once its own retries are exhausted
    #             failed.append(name)
    #             consecutive_fail_count += 1
    #             print(
    #                 f"[DEFAULT STATE] {name} failed after {RELAY_RETRIES} attempts "
    #                 f"({consecutive_fail_count} consecutive real failures)"
    #             )

    #             if consecutive_fail_count >= 5:
    #                 print(
    #                     "[DEFAULT STATE] 5 relays failed consecutively even after "
    #                     "individual retries — this is USB/comms corruption, not a "
    #                     "one-off blip. Stopping sweep and escalating."
    #                 )
    #                 cls._escalate(
    #                     title="⚠ Relay Communication Failure",
    #                     message=(
    #                         "Relay communication has repeatedly failed.\n\n"
    #                         "Possible causes:\n"
    #                         "• ISTJ CONTROLLER entered Bad Authentication mode.\n"
    #                         "• USB communication corruption.\n\n"
    #                         "Recommended Action:\n"
    #                         "Abort the current test.\n"
    #                         "Reconnect the ISTJ CONTROLLER.\n"
    #                         "Reconnect the USB cable.\n"
    #                         "Restart the application."
    #                     ),
    #                 )
    #                 # _escalate() raises TEST_ABORTED_BY_USER — this return
    #                 # is only reached if that call somehow returns normally.
    #                 return False

    #     if failed:
    #         print(f"[DEFAULT STATE] Completed with failures: {failed}")
    #         return False

    #     print("[DEFAULT STATE] All relays OFF ✓")
    #     return True
    #=======================
    #Junction Box ALH4
    #=======================
    
    #=======================
    # J07
    # CMD = 0x17
    #=======================

    @classmethod
    def set_j07_off(cls):
        return cls.send_and_validate(0x17,0x00)

    @classmethod
    def set_j07_on(cls):
        return cls.send_and_validate(0x17,0x01)
    
    #=======================
    # J08
    # CMD = 0x18
    #=======================

    @classmethod
    def set_j08_off(cls):
        return cls.send_and_validate(0x18,0x00)

    @classmethod
    def set_j08_on(cls):
        return cls.send_and_validate(0x18,0x01)
    
    #=======================
    # J09
    # CMD = 0x19
    #=======================

    @classmethod
    def set_j09_off(cls):
        return cls.send_and_validate(0x19,0x00)

    @classmethod
    def set_j09_on(cls):
        return cls.send_and_validate(0x19,0x01)
    
    #=======================
    # J10
    # CMD = 0x1A
    #=======================

    @classmethod
    def set_j10_off(cls):
        return cls.send_and_validate(0x1A,0x00)

    @classmethod
    def set_j10_on(cls):
        return cls.send_and_validate(0x1A,0x01)
    
    #=======================
    # J11
    # CMD = 0x1B
    #=======================

    @classmethod
    def set_j11_off(cls):
        return cls.send_and_validate(0x1B,0x00)

    @classmethod
    def set_j11_on(cls):
        return cls.send_and_validate(0x1B,0x01)
    
    
    #=======================
    # J18
    # CMD = 0x22
    #=======================

    @classmethod
    def set_j18_off(cls):
        return cls.send_and_validate(0x22,0x00)

    @classmethod
    def set_j18_on(cls):
        return cls.send_and_validate(0x22,0x01)
    
    #=======================
    # J19
    # CMD = 0x23
    #=======================

    @classmethod
    def set_j19_off(cls):
        return cls.send_and_validate(0x23,0x00)

    @classmethod
    def set_j19_on(cls):
        return cls.send_and_validate(0x23,0x01)
    
    #=======================
    # J20
    # CMD = 0x24
    #=======================

    @classmethod
    def set_j20_off(cls):
        return cls.send_and_validate(0x24,0x00)

    @classmethod
    def set_j20_on(cls):
        return cls.send_and_validate(0x24,0x01)
    
    
    #=======================
    # J21
    # CMD = 0x25
    #=======================

    @classmethod
    def set_j21_off(cls):
        return cls.send_and_validate(0x25,0x00)

    @classmethod
    def set_j21_on(cls):
        return cls.send_and_validate(0x25,0x01)
    
    #=======================
    # J22
    # CMD = 0x26
    #=======================

    @classmethod
    def set_j22_off(cls):
        return cls.send_and_validate(0x26,0x00)

    @classmethod
    def set_j22_on(cls):
        return cls.send_and_validate(0x26,0x01)
    
    #=======================
    # J23
    # CMD = 0x27
    #=======================

    @classmethod
    def set_j23_off(cls):
        return cls.send_and_validate(0x27,0x00)

    @classmethod
    def set_j23_on(cls):
        return cls.send_and_validate(0x27,0x01)
    
    #=======================
    # J24
    # CMD = 0x28
    #=======================

    @classmethod
    def set_j24_off(cls):
        return cls.send_and_validate(0x28,0x00)

    @classmethod
    def set_j24_on(cls):
        return cls.send_and_validate(0x28,0x01)
    
    
    #=======================
    # J26
    # CMD = 0x2A
    #=======================

    @classmethod
    def set_j26_off(cls):
        return cls.send_and_validate(0x2A,0x00)

    @classmethod
    def set_j26_on(cls):
        return cls.send_and_validate(0x2A,0x01)
    
    
    # ─── Raw frame sender (SYNC / UNSYNC / DEFAULT — slave=0x35 in response) ──
    @classmethod
    def _send_raw_and_check(cls, tx: bytearray,
                             expected_cmd: int, expected_state: int) -> bool:
        """
        Tries the cached last-known-good port first (no device scan). Only
        falls back to a full cls._get_stm32_ports() scan if the cached port
        is missing or fails to respond correctly — same pattern as
        send_and_validate(), including holding _bus_lock around the whole
        cache-check + scan sequence (not just the inner serial I/O).
        """
        def _try_port(port_device: str) -> bool:
            try:
                print(f"[ISTJ CONTROLLER SERIAL] {port_device} OPEN (sync/unsync)")
                ser = serial.Serial(port_device, cls.BAUDRATE, timeout=0.05)
                ser.reset_input_buffer()
                ser.write(tx)
                time.sleep(0.4)
                rx = cls._read_exact_frame(ser, 8)
                ser.close()
                print(f"[ISTJ CONTROLLER SERIAL] {port_device} CLOSED (sync/unsync)")

                if len(rx) != 8:
                    return False

                start, slave, length, rc, rst, rcrc, end, eof = rx

                # Handshake/system responses use slave = 0x35
                if (start  != 0x02 or
                        slave  != 0x35 or    # ← CORRECT for SYNC/UNSYNC/DEFAULT
                        length != 0x02 or
                        rc     != expected_cmd or
                        rst    != expected_state or
                        end    != 0x03 or
                        eof    != 0x0D):
                    return False

                return cls.crc8([start, slave, length, rc, rst, end, eof]) == rcrc

            except Exception:
                return False

        with cls._bus_lock:
            # ── Fast path: try the cached port directly, no enumeration ──
            if cls._cached_port is not None:
                if _try_port(cls._cached_port):
                    return True
                cls._cached_port = None   # cached port didn't answer — stop trusting it

            # ── Slow path: only scans when there's no cached port, or it failed ──
            for port in cls._get_stm32_ports():
                if _try_port(port.device):
                    cls._cached_port = port.device   # remember it for next call
                    return True

            return False
    
    
    @classmethod
    def get_device_info(cls) -> dict | None:
        """Return a validated device-info ACK, reusing a live cached handle."""
        tx = bytearray([0x02, 0x35, 0x02, 0xBB, 0xB0, 0xB1, 0x03, 0x0D])

        def _check(rx: bytes) -> str:
            if not rx:
                return "empty"
            if len(rx) != 8:
                print(f"[ISTJ INFO] Partial frame: {rx.hex(' ')}")
                return "invalid"
            start, slave, length, rc, rst, rcrc, end, eof = rx
            if (start != 0x02 or slave != 0x07 or length != 0x02
                    or rc != 0xBB or rst != 0xB1 or end != 0x03 or eof != 0x0D):
                print(f"[ISTJ INFO] Invalid frame: {rx.hex(' ')}")
                return "invalid"
            if cls.crc8([start, slave, length, rc, rst, end, eof]) != rcrc:
                print(f"[ISTJ INFO] CRC failure: {rx.hex(' ')}")
                return "invalid"
            return "valid"

        def _exchange(ser) -> str:
            ser.reset_input_buffer()
            ser.write(tx)
            time.sleep(0.4)
            return _check(cls._read_exact_frame(ser, 8))

        with cls._bus_lock:
            ser = cls._default_state_conn
            if (cls._cached_port is not None and ser is not None
                    and getattr(ser, "is_open", False)
                    and getattr(ser, "port", None) == cls._cached_port):
                try:
                    outcome = _exchange(ser)
                    if outcome == "valid":
                        return {"ack": True}
                    if outcome == "empty":
                        print("[ISTJ INFO] Empty device-info response on cached handle; retaining it.")
                        return None
                except Exception as exc:
                    print(f"[ISTJ INFO] Cached-handle transport error: {type(exc).__name__}: {exc}")
                try:
                    ser.close()
                except Exception:
                    pass
                cls._default_state_conn = None
                cls._cached_port = None

            def _try_port(port_device: str) -> tuple[bool, bool]:
                try:
                    candidate = serial.Serial(port_device, cls.BAUDRATE, timeout=0.05)
                    try:
                        outcome = _exchange(candidate)
                    finally:
                        candidate.close()
                    return outcome == "valid", outcome == "empty"
                except Exception as exc:
                    print(f"[ISTJ INFO] Probe failed on {port_device}: {type(exc).__name__}: {exc}")
                    return False, False

            if cls._cached_port is not None:
                ok, empty = _try_port(cls._cached_port)
                if ok:
                    return {"ack": True}
                if empty:
                    print("[ISTJ INFO] Empty response on cached address; retaining address for retry.")
                    return None
                cls._cached_port = None

            for port in cls._get_stm32_ports():
                ok, empty = _try_port(port.device)
                if ok:
                    cls._cached_port = port.device
                    return {"ack": True}
                if empty:
                    cls._cached_port = port.device
                    return None
            return None

    @classmethod
    def set_j67_off(cls):
        return cls.send_and_validate(0x53, 0x00)

    @classmethod
    def set_j67_on(cls):
        return cls.send_and_validate(0x53, 0x01)


    #=======================
    # J68
    # CMD = 0x54
    #=======================
    @classmethod
    def set_j68_off(cls):
        return cls.send_and_validate(0x54, 0x00)

    @classmethod
    def set_j68_on(cls):
        return cls.send_and_validate(0x54, 0x01)

    # ======================
    # J12
    # CMD = 0x1C
    # ======================
    @classmethod
    def set_j12_off(cls):
        return cls.send_and_validate(0x1C, 0x00)

    @classmethod
    def set_j12_on(cls):
        return cls.send_and_validate(0x1C, 0x01)

    # ======================
    # J35
    # CMD = 0x33
    # ======================
    @classmethod
    def set_j35_off(cls):
        return cls.send_and_validate(0x33, 0x00)

    @classmethod
    def set_j35_on(cls):
        return cls.send_and_validate(0x33, 0x01)

    # ======================
    # J50
    # CMD = 0x42
    # ======================
    @classmethod
    def set_j50_off(cls):
        return cls.send_and_validate(0x42, 0x00)

    @classmethod
    def set_j50_on(cls):
        return cls.send_and_validate(0x42, 0x01)

    # ======================
    # S27
    # CMD = 0x7A
    # ======================
    @classmethod
    def set_s27_off(cls):
        return cls.send_and_validate(0x7A, 0x00)

    @classmethod
    def set_s27_on(cls):
        return cls.send_and_validate(0x7A, 0x01)

    # ======================
    # S35 / SB-SEL
    # CMD = 0x82
    # ======================
    @classmethod
    def set_s35_off(cls):
        return cls.send_and_validate(0x82, 0x00)

    @classmethod
    def set_s35_on(cls):
        return cls.send_and_validate(0x82, 0x01)
    
    
    # ======================
    # S36 / GEN-LOAD
    # CMD = 0x83
    # ======================
    @classmethod
    def set_s36_off(cls):
        return cls.send_and_validate(0x83, 0x00)

    @classmethod
    def set_s36_on(cls):
        return cls.send_and_validate(0x83, 0x01)


    #=======================
    # J70
    # CMD = 0x56
    #=======================
    @classmethod
    def set_j70_off(cls):
        return cls.send_and_validate(0x56, 0x00)

    @classmethod
    def set_j70_on(cls):
        return cls.send_and_validate(0x56, 0x01)


    #=======================
    # J71
    # CMD = 0x57
    #=======================
    @classmethod
    def set_j71_off(cls):
        return cls.send_and_validate(0x57, 0x00)

    @classmethod
    def set_j71_on(cls):
        return cls.send_and_validate(0x57, 0x01)


    #=======================
    # S01
    # CMD = 0x60
    #=======================
    @classmethod
    def set_s01_off(cls):
        return cls.send_and_validate(0x60, 0x00)

    @classmethod
    def set_s01_on(cls):
        return cls.send_and_validate(0x60, 0x01)


    #=======================
    # S02
    # CMD = 0x61
    #=======================
    @classmethod
    def set_s02_off(cls):
        return cls.send_and_validate(0x61, 0x00)

    @classmethod
    def set_s02_on(cls):
        return cls.send_and_validate(0x61, 0x01)


    #=======================
    # S03
    # CMD = 0x62
    #=======================
    @classmethod
    def set_s03_off(cls):
        return cls.send_and_validate(0x62, 0x00)

    @classmethod
    def set_s03_on(cls):
        return cls.send_and_validate(0x62, 0x01)


    #=======================
    # S04
    # CMD = 0x63
    #=======================
    @classmethod
    def set_s04_off(cls):
        return cls.send_and_validate(0x63, 0x00)

    @classmethod
    def set_s04_on(cls):
        return cls.send_and_validate(0x63, 0x01)


    #=======================
    # S05
    # CMD = 0x64
    #=======================
    @classmethod
    def set_s05_off(cls):
        return cls.send_and_validate(0x64, 0x00)

    @classmethod
    def set_s05_on(cls):
        return cls.send_and_validate(0x64, 0x01)


    #=======================
    # S06
    # CMD = 0x65
    #=======================
    @classmethod
    def set_s06_off(cls):
        return cls.send_and_validate(0x65, 0x00)

    @classmethod
    def set_s06_on(cls):
        return cls.send_and_validate(0x65, 0x01)


    #=======================
    # S07
    # CMD = 0x66
    #=======================
    @classmethod
    def set_s07_off(cls):
        return cls.send_and_validate(0x66, 0x00)

    @classmethod
    def set_s07_on(cls):
        return cls.send_and_validate(0x66, 0x01)


    #=======================
    # S08
    # CMD = 0x67
    #=======================
    @classmethod
    def set_s08_off(cls):
        return cls.send_and_validate(0x67, 0x00)

    @classmethod
    def set_s08_on(cls):
        return cls.send_and_validate(0x67, 0x01)


    #=======================
    # S09
    # CMD = 0x68
    #=======================
    @classmethod
    def set_s09_off(cls):
        return cls.send_and_validate(0x68, 0x00)

    @classmethod
    def set_s09_on(cls):
        return cls.send_and_validate(0x68, 0x01)


    #=======================
    # S10
    # CMD = 0x69
    #=======================
    @classmethod
    def set_s10_off(cls):
        return cls.send_and_validate(0x69, 0x00)

    @classmethod
    def set_s10_on(cls):
        return cls.send_and_validate(0x69, 0x01)


    #=======================
    # S11
    # CMD = 0x6A
    #=======================
    @classmethod
    def set_s11_off(cls):
        return cls.send_and_validate(0x6A, 0x00)

    @classmethod
    def set_s11_on(cls):
        return cls.send_and_validate(0x6A, 0x01)


    #=======================
    # S12
    # CMD = 0x6B
    #=======================
    @classmethod
    def set_s12_off(cls):
        return cls.send_and_validate(0x6B, 0x00)

    @classmethod
    def set_s12_on(cls):
        return cls.send_and_validate(0x6B, 0x01)


    #=======================
    # S13
    # CMD = 0x6C
    #=======================
    @classmethod
    def set_s13_off(cls):
        return cls.send_and_validate(0x6C, 0x00)

    @classmethod
    def set_s13_on(cls):
        return cls.send_and_validate(0x6C, 0x01)


    #=======================
    # S14
    # CMD = 0x6D
    #=======================
    @classmethod
    def set_s14_off(cls):
        return cls.send_and_validate(0x6D, 0x00)

    @classmethod
    def set_s14_on(cls):
        return cls.send_and_validate(0x6D, 0x01)


    #=======================
    # S15
    # CMD = 0x6E
    #=======================
    @classmethod
    def set_s15_off(cls):
        return cls.send_and_validate(0x6E, 0x00)

    @classmethod
    def set_s15_on(cls):
        return cls.send_and_validate(0x6E, 0x01)


    #=======================
    # S16
    # CMD = 0x6F
    #=======================
    @classmethod
    def set_s16_off(cls):
        return cls.send_and_validate(0x6F, 0x00)

    @classmethod
    def set_s16_on(cls):
        return cls.send_and_validate(0x6F, 0x01)


    #=======================
    # S17
    # CMD = 0x70
    #=======================
    @classmethod
    def set_s17_off(cls):
        return cls.send_and_validate(0x70, 0x00)

    @classmethod
    def set_s17_on(cls):
        return cls.send_and_validate(0x70, 0x01)


    #=======================
    # S18
    # CMD = 0x71
    #=======================
    @classmethod
    def set_s18_off(cls):
        return cls.send_and_validate(0x71, 0x00)

    @classmethod
    def set_s18_on(cls):
        return cls.send_and_validate(0x71, 0x01)


    #=======================
    # S19
    # CMD = 0x72
    #=======================
    @classmethod
    def set_s19_off(cls):
        return cls.send_and_validate(0x72, 0x00)

    @classmethod
    def set_s19_on(cls):
        return cls.send_and_validate(0x72, 0x01)


    #=======================
    # S21
    # CMD = 0x74
    #=======================
    @classmethod
    def set_s21_off(cls):
        return cls.send_and_validate(0x74, 0x00)

    @classmethod
    def set_s21_on(cls):
        return cls.send_and_validate(0x74, 0x01)


    #=======================
    # S22
    # CMD = 0x75
    #=======================
    @classmethod
    def set_s22_off(cls):
        return cls.send_and_validate(0x75, 0x00)

    @classmethod
    def set_s22_on(cls):
        return cls.send_and_validate(0x75, 0x01)

    
    #=======================
    # S28
    # CMD = 0x7B
    # STATES:
    #   0x00 -> 8 ohms
    #   0x01 -> Neutral
    #   0x02 -> 600 ohms
    #=======================
    @classmethod
    def set_s28_8ohms(cls):
        return cls.send_and_validate(0x7B, 0x01)

    @classmethod
    def set_s28_neutral(cls):
        return cls.send_and_validate(0x7B, 0x00)

    @classmethod
    def set_s28_600ohms(cls):
        return cls.send_and_validate(0x7B, 0x02)


    #=======================
    # S29
    # CMD = 0x7C
    #=======================
    @classmethod
    def set_s29_off(cls):
        return cls.send_and_validate(0x7C, 0x00)

    @classmethod
    def set_s29_on(cls):
        return cls.send_and_validate(0x7C, 0x01)

    
    
    
    
