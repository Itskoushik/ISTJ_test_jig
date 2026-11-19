from typing import Callable

from core.stm32_commands import STM32RelayController
from core.terminal_logging import safe_print as print


def discover_microcontroller(log: Callable[[str, bool], None]) -> bool:
    """Discover and synchronize ISTJ using the shared, authoritative resolver."""
    try:
        result = STM32RelayController.prepare_and_sync(
            max_attempts=10,
            delay=1.0,
            return_metadata=True,
        )
    except Exception as exc:
        log(f"ISTJ discovery failed: {type(exc).__name__}: {exc}", True)
        return False

    if isinstance(result, dict):
        readiness = result.get("status")
        port = result.get("port")
        detail = result.get("error") or ""
    else:
        # Preserve compatibility with callers/tests that replace the shared
        # method with its legacy string result.
        readiness = result
        port = STM32RelayController._cached_port
        detail = getattr(STM32RelayController, "_last_sync_error", "")

    if readiness not in ("SYNC_CONFIRMED", "ALREADY_SYNCED"):
        log(
            "ISTJ synchronization failed."
            + (f" {detail}" if detail else ""),
            True,
        )
        return False

    if readiness == "SYNC_CONFIRMED":
        print(f"SYNC ACK received on {port or 'port unavailable'} — controller confirmed SYNCED ✓")
        log("ISTJ sync confirmed ✓", False)
    else:
        print(f"SYNC returned empty on {port or 'port unavailable'} — controller already synced")
        log("ISTJ already in sync ✓", False)

    _log_mcu_details(log, port, info=None)
    log("ISTJ connected successfully ✓", False)
    return True


def _log_mcu_details(log: Callable, port: str | None, info: dict | None):
    """Log the configured ISTJ identity and dynamically confirmed COM port."""
    values = {
        "Manufacturer": "Zing Technologies",
        "Model": "ISTJ",
        # Some units use 71602-01; set this to 7160-01 when using that unit.
        "Serial No": "71602-01",
        "Firmware": "00.01.01",
        "Port": port or "Not available",
        "Baud Rate": "115200",
    }
    lines = ["──────── ISTJ Details ────────"]
    lines.extend(f"  {label:<12}: {value}" for label, value in values.items())
    lines.append("──────────────────────────────")
    for line in lines:
        print(line)
        log(line, False)
