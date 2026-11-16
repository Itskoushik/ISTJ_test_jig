"""Track the latest acknowledged Full Test relay state by relay group."""

import threading
import time


# These groups are the binary relay command pairs actually defined in
# core.stm32_commands.STM32RelayController. The state domain is per group.
_BINARY_RELAY_GROUPS = (
    "j07", "j08", "j09", "j10", "j11", "j12", "j13", "j14", "j15",
    "j16", "j18", "j19", "j20", "j21", "j22", "j23", "j24", "j26",
    "j27", "j29", "j30", "j31", "j32", "j33", "j34", "j35", "j36",
    "j37", "j38", "j39", "j40", "j41", "j42", "j43", "j44", "j45",
    "j46", "j47", "j48", "j49", "j50", "j51", "j52", "j53", "j54",
    "j67", "j68", "j70", "j71", "s01", "s02", "s03", "s04", "s05",
    "s06", "s07", "s08", "s09", "s10", "s11", "s12", "s13", "s14",
    "s15", "s16", "s17", "s18", "s19", "s21", "s22", "s24", "s25",
    "s26", "s27", "s29", "s30", "s32", "s33", "s34", "s35", "s36",
)

# Explicit command registry: binary groups above support only ON/OFF, while
# the three special groups below have their own real state domains. Defaults
# are tracked as states too because Full Test restore does not run a reset sweep.
_COMMAND_STATES = {
    f"set_{group}_{state.lower()}": (group, state)
    for group in _BINARY_RELAY_GROUPS
    for state in ("OFF", "ON")
}
_COMMAND_STATES.update({
    "set_s23_local": ("s23", "LOCAL"),
    "set_s23_remote": ("s23", "REMOTE"),
    "set_s31_8ohm": ("s31", "8OHM"),
    "set_s31_neutral": ("s31", "NEUTRAL"),
    "set_s31_600ohm": ("s31", "600OHM"),
    "set_s28_8ohms": ("s28", "8OHM"),
    "set_s28_neutral": ("s28", "NEUTRAL"),
    "set_s28_600ohms": ("s28", "600OHM"),
})


class RelayStateTracker:
    """Keep one latest successfully acknowledged command per relay group."""

    _states = {}       # group -> (state, command_name, command_function)
    _order = []        # first-seen group order, retained on state replacement
    _lock = threading.RLock()
    last_restore_failures = []

    @classmethod
    def record(cls, cmd_name: str, cmd_func) -> None:
        """Record a successful command using the explicit command registry."""
        mapping = _COMMAND_STATES.get(cmd_name.lower())
        if mapping is None:
            # Synchronization and bulk reset routines do not describe a single
            # relay state and are intentionally not entered in the snapshot.
            return
        group, state = mapping
        with cls._lock:
            if group not in cls._states:
                cls._order.append(group)
            cls._states[group] = (state, cmd_name, cmd_func)

    @classmethod
    def restore_all(cls, screen=None, delay: float = 1.0,
                    readiness_confirmed: bool = False) -> bool:
        """Restore an exact snapshot of the latest tracked relay states.

        No global reset is run: the command for each saved state is sent
        directly, including binary OFF and the LOCAL/NEUTRAL defaults.
        """
        def log(message, error=False):
            if screen is not None:
                screen.log_signal.emit(message, error)
            else:
                print(f"[RELAY RESTORE] {message}")

        cls.last_restore_failures = []
        with cls._lock:
            snapshot = [(g, *cls._states[g]) for g in cls._order if g in cls._states]

        if not snapshot:
            log("No relay state to restore", False)
            return True

        from core.stm32_commands import STM32RelayController

        if not readiness_confirmed:
            readiness = STM32RelayController.wait_until_ready(
                max_attempts=3, delay=0.25, screen=screen
            )
            if readiness not in ("SYNC_CONFIRMED", "ALREADY_SYNCED"):
                cls.last_restore_failures = ["ALL (ISTJ CONTROLLER not ready)"]
                log("ISTJ CONTROLLER is not ready; relay restoration was not attempted.", True)
                return False

        log(f"Restoring {len(snapshot)} latest relay state(s)…", False)
        failures = []
        for index, (group, state, cmd_name, cmd_func) in enumerate(snapshot, 1):
            if getattr(screen, "abort_event", None) and screen.abort_event.is_set():
                failures.extend(snapshot[index - 1:])
                log("Relay restore aborted", True)
                break

            print(f"[RELAY RESTORE] [{index}/{len(snapshot)}] {group.upper()} -> {state} ({cmd_name})")
            try:
                restored = STM32RelayController.send_with_retry(cmd_func)
            except Exception as exc:
                restored = False
                log(f"Exception restoring {group.upper()} to {state}: {type(exc).__name__}: {exc}", True)
            if not restored:
                failures.append((group, state, cmd_name, cmd_func))
                log(f"Failed to restore {group.upper()} to {state}.", True)
            time.sleep(delay)

        cls.last_restore_failures = [
            f"{entry[0]} ({entry[1]})" for entry in failures
        ]
        if failures:
            log("Relay restoration incomplete: " + ", ".join(cls.last_restore_failures), True)
            return False

        log(f"Relay state restored successfully ({len(snapshot)}/{len(snapshot)} acknowledged).", False)
        return True

    @classmethod
    def clear(cls) -> None:
        with cls._lock:
            cls._states.clear()
            cls._order.clear()
            cls.last_restore_failures = []

    @classmethod
    def snapshot(cls):
        """Return a stable, read-only-by-convention snapshot for diagnostics/tests."""
        with cls._lock:
            return {group: state for group, (state, _, _) in cls._states.items()}
