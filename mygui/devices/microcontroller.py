from typing import Callable

from core.stm32_commands import STM32RelayController
from core.terminal_logging import safe_print as print


def discover_microcontroller(log: Callable[[str, bool], None], abort_event=None) -> bool:
    """Discover and synchronize ISTJ using the shared, authoritative resolver."""
    try:
        result = STM32RelayController.prepare_and_sync(
            max_attempts=10,
            delay=1.0,
            abort_event=abort_event,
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

    if readiness != "SYNC_CONFIRMED":
        log(
            "ISTJ synchronization failed."
            + (f" {detail}" if detail else ""),
            True,
        )
        return False

    print(f"SYNC response received on {port or 'port unavailable'} — controller ready ✓")
    log("ISTJ sync confirmed ✓", False)

    _log_mcu_details(log, port, info=None)
    log("ISTJ connected successfully ✓", False)
    return True


def _log_mcu_details(log: Callable, port: str | None, info: dict | None):
    """Log the configured ISTJ identity and dynamically confirmed COM port."""
    values = {
        "Manufacturer": "Zing Technologies",
        "Model": "ISTJ",
        "Serial No": "71601-01",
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
