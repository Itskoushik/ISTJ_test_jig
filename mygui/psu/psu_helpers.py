# psu/psu_helpers.py
import time
import pyvisa
from psu.psu_transactions import run_psu_transaction
from psu.psu_transactions import get_psu_recovery_lock

# Same identifiers DeviceMonitor already uses for PSU — keep these two
# in sync if the PSU model ever changes.
_PSU_VID_KEYWORDS = ["0x1AB1"]      # RIGOL VID
_PSU_PID_KEYWORDS = ["0x0E11"]      # DP800 series PID
_PSU_IDN_KEYWORDS = ["DP8", "RIGOL"]


def open_fresh_dp832_session(rm, psu_lock, preferred_resource=None,
                             expected_identity=None, lock_held=False,
                             targeted_discovery=False):
    """Discover and open the intended DP832 using the supplied fresh manager.

    The caller must already have stopped PSU consumers. The shared I/O lock
    covers discovery, opening and IDN queries so no other PSU operation can
    overlap session replacement. The saved VISA address is a preference, not
    an identity substitute: if it is absent or identifies a different unit,
    filtered candidates are checked by *IDN? and serial when available.
    ``targeted_discovery`` uses VISA's USB VID/PID expression so an in-test
    recovery enumerates DP832 candidates without probing other instruments.
    """
    if rm is None or psu_lock is None:
        raise RuntimeError("A validated ResourceManager and shared PSU lock are required")

    def _open():
        errors = []
        expected_serial = None
        if expected_identity:
            fields = [field.strip() for field in expected_identity.split(",")]
            if len(fields) > 2:
                expected_serial = fields[2]

        def identify(resource):
            instrument = None
            try:
                instrument = rm.open_resource(resource, timeout=3000)
                identity = instrument.query("*IDN?").strip()
                fields = [field.strip() for field in identity.split(",")]
                if (len(fields) < 2 or "RIGOL" not in fields[0].upper()
                        or fields[1].upper() != "DP832"):
                    raise RuntimeError(
                        f"Unexpected instrument at {resource!r}: {identity!r}"
                    )
                if expected_serial and (len(fields) < 3 or fields[2] != expected_serial):
                    raise RuntimeError(
                        f"PSU serial mismatch at {resource!r}: {identity!r}"
                    )
                result = (instrument, resource, identity)
                instrument = None  # ownership transfers to the caller
                return result
            except Exception as exc:
                errors.append(f"{resource}: {type(exc).__name__}: {exc}")
                return None
            finally:
                if instrument is not None:
                    try:
                        instrument.close()
                    except Exception:
                        pass

        # Try the last known exact resource before VISA enumeration. Enumeration
        # can temporarily omit an attached instrument during USB re-enumeration;
        # requiring it first prevents a direct, identity-checked reopen.
        if preferred_resource:
            preferred = identify(preferred_resource)
            if preferred is not None:
                print(
                    f"[PSU RECOVERY DIAGNOSTIC] direct_open=PASS resource={preferred_resource!r} "
                    f"manager_id={id(rm)} identity={preferred[2]!r}", flush=True,
                )
                return preferred

        expression = "USB?*::0x1AB1::0x0E11::*::INSTR" if targeted_discovery else None
        try:
            resources = tuple(rm.list_resources(expression) if expression else rm.list_resources())
        except Exception as exc:
            raise RuntimeError(
                "PSU VISA enumeration failed after direct-address attempt; "
                f"manager_id={id(rm)} preferred_resource={preferred_resource!r} "
                f"expression={expression!r} error={type(exc).__name__}: {exc}; "
                f"direct_open_errors={'; '.join(errors) or 'none'}"
            ) from exc
        filtered = tuple(
            resource for resource in resources
            if not resource.startswith("ASRL")
            and any(vid in resource for vid in _PSU_VID_KEYWORDS)
            and any(pid in resource for pid in _PSU_PID_KEYWORDS)
        )
        print(
            f"[PSU RECOVERY DIAGNOSTIC] direct_open=FAILED manager_id={id(rm)} "
            f"preferred_resource={preferred_resource!r} expression={expression!r} "
            f"visible_resources={resources!r} filtered_psu_candidates={filtered!r} "
            f"direct_open_errors={'; '.join(errors) or 'none'}",
            flush=True,
        )

        remaining = tuple(
            resource for resource in filtered if resource != preferred_resource
        )
        matches = []
        for resource in remaining:
            match = identify(resource)
            if match is not None:
                matches.append(match)

        if len(matches) == 1:
            return matches[0]
        for instrument, _resource, _identity in matches:
            try:
                instrument.close()
            except Exception:
                pass
        if len(matches) > 1:
            raise RuntimeError(
                "Multiple Rigol DP832 instruments match the registered identity; "
                "resource selection is ambiguous"
            )
        detail = "; ".join(errors) if errors else "no candidate DP832 resource found"
        raise RuntimeError(f"Could not establish a fresh Rigol DP832 session: {detail}")

    if lock_held:
        return _open()
    with psu_lock:
        return _open()


def find_psu(rm=None, exclude_resources=None):
    """
    Scan VISA resources for a Rigol DP8xx-series PSU.
    Standalone — creates its own ResourceManager if none is given.
    Also accepts a PSUAutomation instance (its .rm is unwrapped),
    so PSUAutomation.find_psu(self) still works unchanged.

    Filters by VID/PID BEFORE opening any resource. This is required —
    opening a resource string that's already claimed by another live
    instrument (e.g. the oscilloscope, mid-command) can interrupt that
    instrument's transaction and knock it offline. Never widen this to
    a blind "try every resource" scan again.

    exclude_resources: optional set of VISA resource strings to skip
    outright (e.g. resources already known to belong to the scope/DMM).
    """
    if rm is not None and hasattr(rm, "rm"):
        rm = rm.rm  # unwrap PSUAutomation -> its ResourceManager

    own_rm = rm is None
    if own_rm:
        rm = pyvisa.ResourceManager()

    exclude_resources = exclude_resources or set()

    try:
        for res in rm.list_resources():
            if res.startswith("ASRL"):
                continue  # PSU is never on a COM port
            if res in exclude_resources:
                continue

            # ── VID/PID filter BEFORE opening — do not touch resources
            # that can't possibly be the PSU. ──
            if not any(v in res for v in _PSU_VID_KEYWORDS):
                continue
            if not any(p in res for p in _PSU_PID_KEYWORDS):
                continue

            inst = None
            try:
                inst = rm.open_resource(res, timeout=3000)
                time.sleep(0.3)  # let USB enumeration settle, mirrors DeviceMonitor
                idn = inst.query("*IDN?").strip()
                if any(kw in idn.upper() for kw in _PSU_IDN_KEYWORDS):
                    print(f"[PSU] Connected: {idn}")
                    return inst
                inst.close()
            except Exception:
                if inst is not None:
                    try:
                        inst.close()
                    except Exception:
                        pass
                continue
    except Exception as e:
        print(f"[PSU HELPER] find_psu scan failed: {e}")
    return None


def find_psu_specific(resource_string: str, rm=None):
    """
    Fast-path reconnect to a PREVIOUSLY KNOWN PSU resource, without calling
    rm.list_resources(). A full bus enumeration touches every USB-TMC
    device and can transiently disrupt other live USB VISA sessions (e.g.
    the oscilloscope) — this avoids that entirely when the PSU's resource
    string from before the disconnect is already known.

    Returns the open instrument on success, None on failure. Recovery callers
    must fail safely rather than enumerate unrelated VISA resources.
    """
    if not resource_string:
        return None

    if rm is not None and hasattr(rm, "rm"):
        rm = rm.rm

    own_rm = rm is None
    if own_rm:
        rm = pyvisa.ResourceManager()

    inst = None
    try:
        inst = rm.open_resource(resource_string, timeout=3000)
        time.sleep(0.3)
        idn = inst.query("*IDN?").strip()
        if any(kw in idn.upper() for kw in _PSU_IDN_KEYWORDS):
            print(f"[PSU] Reconnected directly to known resource: {idn}")
            return inst
        inst.close()
    except Exception as e:
        if inst is not None:
            try:
                inst.close()
            except Exception:
                pass
        print(f"[PSU HELPER] find_psu_specific({resource_string}) failed: {e}")
    return None

import time

def turn_off_psu_channel(psu_owner, channel: int, psu_lock=None) -> bool:
    """Turn off one channel using the authoritative owner's current session.

    NOTE: kept for any other individual-channel caller in the codebase.
    turn_off_all_psu_channels() below no longer calls this — it needs the
    whole CH1→CH2→CH3 sequence under ONE lock acquisition, not one
    acquire/release per channel.
    """
    if psu_owner is None or channel not in (1, 2, 3):
        return False
    try:
        def _off(inst):
            inst.write(f"INST:NSEL {channel}")
            inst.write("OUTP OFF")
            return inst.query("OUTP?").strip().upper() in ("0", "OFF")
        return run_psu_transaction(psu_owner, None, None, _off)
    except Exception as e:
        print(f"[PSU HELPER] turn_off_psu_channel(CH{channel}) failed: {e}")
        return False


def ensure_psu_channel_off(psu_owner, channel: int, psu_lock=None) -> bool:
    """Ensure one channel is OFF and confirm it by output-state readback.

    ``psu_owner`` must be the authoritative ConnectionWorker (or another
    owner publishing ``psu_inst`` and ``psu_lock`` under the same lock).
    A cached VISA handle is deliberately rejected. An unexpected first read
    is treated as unknown: issue OFF, then require an explicit OFF readback.
    """
    if psu_owner is None or channel not in (1, 2, 3):
        return False

    query = f"OUTP? CH{channel}"
    off_command = f"OUTP CH{channel},OFF"

    def _read_state(inst):
        time.sleep(0.05)
        raw = inst.query(query)
        state = str(raw).strip().upper()
        if state in ("0", "OFF"):
            return "OFF"
        if state in ("1", "ON"):
            return "ON"
        raise ValueError(f"PSU CH{channel} returned an invalid state: {raw!r}")

    def _recover_transport(failure):
        """Replace only the failed DP832 session through its existing owner."""
        print(
            f"[INSTRUMENT CHECK] device=PSU operation=CH{channel}_STATE_READ "
            f"result=TRANSPORT_FAILURE error={type(failure).__name__}: {failure}",
            flush=True,
        )
        publish = getattr(psu_owner, "publish_psu_session", None)
        manager = getattr(psu_owner, "resource_managers", {}).get("psu")
        resource = getattr(psu_owner, "psu_connection", None)
        old = getattr(psu_owner, "psu_inst", None)
        identity = getattr(psu_owner, "psu_identity", None)
        if not callable(publish) or manager is None or not resource:
            print(
                "[DEVICE RECOVERY] device=PSU event=FAILED "
                "reason=targeted-session-context-unavailable",
                flush=True,
            )
            return False

        gate = get_psu_recovery_lock(psu_owner, getattr(psu_owner, "psu_lock", None))
        with gate:
            # Mark the shared session down first so neither test code nor the
            # monitor treats the failed handle as a valid channel read.
            if getattr(psu_owner, "psu_inst", None) is old:
                publish(None, "PSU transport failure during CH state verification")
            if old is not None:
                try:
                    old.close()
                except Exception as close_error:
                    print(f"[DEVICE RECOVERY] device=PSU stale-session close failed: {close_error}", flush=True)
            print("[DEVICE RECOVERY] device=PSU event=RECOVERY_QUEUED source=CH_STATE_TRANSPORT_FAILURE", flush=True)
            try:
                try:
                    replacement, new_resource, new_identity = open_fresh_dp832_session(
                        manager, getattr(psu_owner, "psu_lock", None),
                        preferred_resource=resource, expected_identity=identity,
                        targeted_discovery=True,
                    )
                except Exception as first_error:
                    # Match the established PSU cleanup recovery: replace the
                    # PSU manager only after the current manager has failed,
                    # leaving any other instrument manager/handle untouched.
                    try:
                        from devices import power_supply
                        manager = power_supply.recover_resource_manager()
                        replacement, new_resource, new_identity = open_fresh_dp832_session(
                            manager, getattr(psu_owner, "psu_lock", None),
                            preferred_resource=resource, expected_identity=identity,
                            targeted_discovery=True,
                        )
                    except Exception as second_error:
                        raise RuntimeError(
                            f"Targeted PSU session recovery failed: {second_error}"
                        ) from second_error
                print("[DEVICE RECOVERY] device=PSU event=SESSION_OPENED", flush=True)
                print("[DEVICE RECOVERY] device=PSU event=IDENTITY_VALIDATED", flush=True)
                # ConnectionWorker publication is the authoritative owner
                # path; its existing DeviceMonitor subscriber updates the
                # registry and rebinds PSU listeners/consumers.
                publish(
                    replacement, "Targeted PSU recovery after CH state transport failure",
                    resource_name=new_resource, identity=new_identity,
                    resource_manager=manager,
                )
                print("[DEVICE RECOVERY] device=PSU event=SESSION_OWNER_PUBLISHED", flush=True)
                return True
            except Exception as recovery_error:
                print(
                    f"[DEVICE RECOVERY] device=PSU event=FAILED "
                    f"error={type(recovery_error).__name__}: {recovery_error}", flush=True,
                )
                return False

    try:
        try:
            state = run_psu_transaction(psu_owner, None, None, _read_state)
        except ValueError as exc:
            print(f"[PSU STATE] device=PSU channel=CH{channel} communication=VALID output_state=UNKNOWN error={exc}", flush=True)
            return False
        except Exception as exc:
            if not _recover_transport(exc):
                return False
            # Recovery has validated/published the replacement. Re-read its
            # actual state before deciding whether an OFF command is needed.
            try:
                state = run_psu_transaction(psu_owner, None, None, _read_state)
            except Exception as retry_error:
                print(
                    f"[INSTRUMENT CHECK] device=PSU operation=CH{channel}_STATE_READ "
                    f"result=TRANSPORT_FAILURE error={type(retry_error).__name__}: {retry_error}",
                    flush=True,
                )
                return False

        if state == "OFF":
            print(f"[PSU STATE] device=PSU channel=CH{channel} communication=VALID output_state=OFF", flush=True)
            return True

        print(f"[PSU STATE] device=PSU channel=CH{channel} communication=VALID output_state=ON", flush=True)
        def _turn_off_and_verify(inst):
            inst.write(off_command)
            time.sleep(0.05)
            return _read_state(inst) == "OFF"

        try:
            return bool(run_psu_transaction(psu_owner, None, None, _turn_off_and_verify))
        except ValueError as exc:
            print(f"[PSU STATE] device=PSU channel=CH{channel} communication=VALID output_state=UNKNOWN error={exc}", flush=True)
            return False
        except Exception as exc:
            # A transport failure during OFF/write/readback is not a channel
            # result. Recover only the PSU, then verify the real output state;
            # never blindly replay the ambiguous OFF command.
            if not _recover_transport(exc):
                return False
            try:
                state = run_psu_transaction(psu_owner, None, None, _read_state)
                if state == "OFF":
                    return True
                # A fresh, validated session explicitly reports ON, so a new
                # channel-specific OFF request is now safe to make.
                return bool(run_psu_transaction(psu_owner, None, None, _turn_off_and_verify))
            except Exception as retry_error:
                print(f"[PSU HELPER] ensure_psu_channel_off(CH{channel}) failed after targeted recovery: {retry_error}", flush=True)
                return False
    except Exception as e:
        print(f"[PSU HELPER] ensure_psu_channel_off(CH{channel}) failed: {type(e).__name__}: {e}", flush=True)
        return False


def turn_off_all_psu_channels(psu_owner, psu_lock=None) -> bool:
    """
    Turn OFF CH1, CH2, CH3 as ONE atomic sequence — a single lock
    acquisition covers every channel's OFF write AND its verification
    read, so nothing else touching the shared PSU handle (PSUListener
    *IDN?, STM32Listener OUTP? CH3, a stray reconnect, etc.) can
    interleave a command between channels or between "OFF" and its
    verification read.

    Each channel is selected via INST:NSEL exactly ONCE — OFF is written
    and then immediately verified with OUTP? before moving to the next
    channel, instead of a full OFF pass over all channels followed by a
    second full verification pass. Same guarantee (every OFF is read
    back, never just trusted), half the channel-select traffic.

    Never opens a new VISA connection, never calls find_psu(). If a
    channel's OFF write or its verification raises, that channel is
    logged and marked failed, but the remaining channels are still
    attempted — one bad channel must not skip the others.
    """
    if psu_owner is None:
        return False

    results = {1: False, 2: False, 3: False}

    def _do(inst):
        for ch in (1, 2, 3):
            try:
                inst.write(f"INST:NSEL {ch}")
                time.sleep(0.05)
                inst.write("OUTP OFF")
                time.sleep(0.05)
                state = inst.query("OUTP?").strip().upper()
                if state in ("0", "OFF"):
                    print(f"[PSU SHUTDOWN] CH{ch} OFF verified")
                    results[ch] = True
                else:
                    print(f"[PSU SHUTDOWN] CH{ch} OFF verification FAILED (reported: {state!r})")
                    results[ch] = False
            except Exception as e:
                print(f"[PSU HELPER] turn_off_all_psu_channels: CH{ch} failed: {e}")
                results[ch] = False

    try:
        run_psu_transaction(psu_owner, None, None, _do)
    except Exception as e:
        print(f"[PSU HELPER] turn_off_all_psu_channels failed: {e}")
        return False

    return all(results.values())


def turn_on_psu_channel(psu_owner, channel: int, voltage: float, current: float,
                         psu_lock=None, guard=None) -> bool:
    """
    Configure and enable a channel using the authoritative owner's session.
    Cached VISA handles are rejected; session resolution happens under the
    shared PSU lock through ``run_psu_transaction``.

    guard: optional zero-arg callable returning True if it is still safe to
    energize the channel. Checked ONLY immediately before the physical
    "OUTP ON" write, while holding psu_lock — a check performed before this
    function was called (or before the lock was acquired) is not trusted,
    since abort/disconnect can land in that gap. If guard() returns False,
    voltage/current are still configured (harmless) but OUTP ON is skipped
    and this function returns False.
    """
    if psu_owner is None or channel not in (1, 2, 3):
        return False
    try:
        result = {"energized": False}

        def _do(inst):
            inst.write(f"SOUR{channel}:VOLT {voltage}")
            time.sleep(0.05)
            inst.write(f"SOUR{channel}:CURR {current}")
            time.sleep(0.05)
            # ── Final guard, checked immediately before the physical write,
            # while still holding the lock. Do NOT trust any check made
            # before this function was entered. ──
            if guard is not None and not guard():
                print(f"[PSU HELPER] Ch{channel} OUTP ON blocked by guard (abort/disconnect active)")
                return
            inst.write(f":OUTP CH{channel},ON")
            time.sleep(0.05)
            state = inst.query(f":OUTP? CH{channel}").strip().upper()
            result["energized"] = state in ("1", "ON")

        run_psu_transaction(psu_owner, None, None, _do)
        return result["energized"]
    except Exception as e:
        print(f"[PSU HELPER] turn_on_psu_channel(Ch{channel}) failed: {e}")
        return False
