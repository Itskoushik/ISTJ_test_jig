import pyvisa
import math
from typing import Callable, Optional, Tuple

TARGET_ID_KEYWORDS = ["RIGOL", "DP832"]


# Make rm a module-level or class-level variable
_rm = None
def get_resource_manager():
    global _rm
    if _rm is None:
        _rm = pyvisa.ResourceManager()
    return _rm


def recover_resource_manager():
    """Replace a manager proven unusable without closing borrowed sessions.

    Callers must first quiesce instrument consumers. The old manager is left
    open because other device handles may still reference it.
    """
    global _rm
    _rm = pyvisa.ResourceManager()
    return _rm
def discover_power_supply(log, claimed_resources):
    try:
        rm = get_resource_manager()
        resources = rm.list_resources()

        if not resources:
            log("No VISA resources found. Check PSU connection.", True)
            return False, None, None

        log("Scanning VISA resources for Power Supply...", False)

        for res in resources:
            if res in claimed_resources:
                continue

            try:
                inst = rm.open_resource(res, timeout=3000)

                idn = inst.query("*IDN?").strip()

                if all(k in idn for k in TARGET_ID_KEYWORDS):
                    parts = [p.strip() for p in idn.split(",")]

                    manufacturer = parts[0] if len(parts) > 0 else "Unknown"
                    model = parts[1] if len(parts) > 1 else "Unknown"
                    serial = parts[2] if len(parts) > 2 else "Unknown"
                    firmware = parts[3] if len(parts) > 3 else "Unknown"

                    log("──────── Power Supply Details ────────", False)
                    log(f"Power Supply found at {res} ✓", False)
                    log(f"  Manufacturer: {manufacturer}", False)
                    log(f"  Model: {model}", False)
                    log(f"  Serial Number: {serial}", False)
                    log(f"  Firmware Version: {firmware}", False)
                    log("──────────────────────────────────────", False)

                    claimed_resources.add(res)

                    # ✅ RETURN LIVE INSTANCE (DO NOT CLOSE)
                    return True, res, inst

                # ❌ Only close if NOT matched
                inst.close()

            except Exception:
                continue

        log("No RIGOL DP832 Power Supply detected.", True)
        return False, None, None

    except Exception as e:
        log(f"Power Supply discovery error: {str(e)}", True)
        return False, None, None



def force_other_channels_off(inst, psu_lock=None):
    if inst is None or psu_lock is None:
        raise RuntimeError("A live PSU handle and shared PSU lock are required")
    with psu_lock:
        for ch in [2, 3]:
            inst.write(f"INST:NSEL {ch}")
            inst.write("OUTP OFF")
    print("⛔ CH2 & CH3 forced OFF and frozen")
    
def _check_current(inst_or_owner, channel, min_val=None, max_val=None, *,
                   psu_lock=None, transaction=None, owner=None):
    def read_selected(active_inst):
        if channel == 3:
            # This explicit channel-qualified query is independent of the
            # PSU's previously selected output channel.
            raw = active_inst.query(":MEAS:CURR? CH3")
        else:
            active_inst.write(f"INST:NSEL {channel}")
            raw = active_inst.query("MEAS:CURR?")
        current = float(str(raw).strip())
        if not math.isfinite(current):
            raise ValueError(f"Invalid CH{channel} current response: {raw!r}")
        return current

    try:
        if callable(transaction):
            current = transaction(read_selected)
        elif owner is not None:
            from psu.psu_transactions import run_psu_transaction
            current = run_psu_transaction(
                owner, getattr(owner, "psu_lock", None), getattr(owner, "psu_inst", None),
                read_selected,
            )
        elif inst_or_owner is not None and psu_lock is not None:
            with psu_lock:
                current = read_selected(inst_or_owner)
        else:
            raise RuntimeError("A shared PSU transaction context is required")

        observation = f"CH{channel} Current = {current:.2f} A"
        if min_val is not None and max_val is not None:
            observation += f" [{min_val:.2f}–{max_val:.2f} A]"

        if min_val is None or max_val is None or min_val <= current <= max_val:
            return {
                "observation": observation + " (Within Range)",
                "result": "PASS",
                "value": current if channel == 3 else f"{current:.2f} A"
            }
        else:
            return {
                "observation": observation + " (Out of Range)",
                "result": "FAIL",
                "value": current if channel == 3 else f"{current:.2f} A"
            }

    except Exception as e:
        return {
            "observation": f"Error: {str(e)}",
            "result": "FAIL",
            "value": None
        }

def check_current_ch1(inst_or_owner, min_val=1.3, max_val=2.0, *,
                      psu_lock=None, transaction=None, owner=None):
    return _check_current(
        inst_or_owner, 1, min_val, max_val,
        psu_lock=psu_lock, transaction=transaction, owner=owner,
    )

def check_current_ch3(inst=None, *, owner=None, psu_lock=None, transaction=None):
    return _check_current(
        inst, 3, owner=owner, psu_lock=psu_lock, transaction=transaction,
    )


def connect_power_supply(resource: str):
    rm = get_resource_manager()
    return rm.open_resource(resource, timeout=3000)

def disconnect_power_supply(inst):
    try:
        if inst:
            inst.close()
    except:
        pass

    
def reset_resource_manager():
    """Keep the process-wide VISA manager alive while sessions may be borrowed.

    Connection retries replace the PSU instrument handle, not its manager.
    PyVISA does not expose a reliable way to determine whether another
    component still owns a live resource from this manager, so closing it
    here could invalidate that component's session.
    """
    return _rm
