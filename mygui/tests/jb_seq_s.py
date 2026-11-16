from tests import (
    power_supply,
    user_override_cvr_output,
    user_override_ics_vol,
    user_primary_ics_sonic,
    user_primary_ics_vol,
    user_primary_ics_control,
    user_primary_tx_ptt,
    user_private_ics_vol,
    user_transmit_tx_output,
    user_recieve_rx_select,
    ground_crew_ics_volume,
    ground_crew_ics_limiter,
    ground_crew_private,
    ground_crew_override,
    ground_crew_cvr_output,
    box_init
)

import time
from PyQt5.QtWidgets import QApplication
from core.stm32_commands import STM32RelayController
from core.paths import RESOURCES_DIR
from psu.psu_helpers import ensure_psu_channel_off
from devices.apx_analyzer import ensure_apx_generator_off_for_relay_reset
from core.excel_logger import reset_column_offset, next_column, reset_row_offset, next_row
_CONNECTOR_IMAGES = {
    "J103": RESOURCES_DIR / "j103.jpeg",
    "J104": RESOURCES_DIR / "j104.jpeg",
    "J105": RESOURCES_DIR / "j105.jpeg",
    "J106": RESOURCES_DIR / "j106.jpeg",
    "J107": RESOURCES_DIR / "j107.jpeg",
}

def _connector_image(connector):
    """Return path to the connector's reference image (e.g. j103.jpeg)."""
    return _CONNECTOR_IMAGES.get(connector)


def _run_inspectable(screen, run_test):
    checkpoint = getattr(screen, "inspection_checkpoint", None)
    if checkpoint:
        checkpoint()
    result = run_test(screen)
    if checkpoint:
        checkpoint()
    return result

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def should_run(screen, parent, sub=None):
    for t in screen.selected_tests:
        if "::" in t:
            p, s = t.split("::")
        else:
            p = t
            s = None
        if p.strip() == parent and (sub is None or s == sub):
            return True
    return False
_GROUND_CREW_PARENTS = {
    "GROUND CREW PRIMARY INTERCOM CHANNEL TEST",
    "GROUND CREW PRIVATE INTERCOM CHANNEL TEST",
    "GROUND CREW OVERRIDE INTERCOM CHANNEL TEST",
    "GROUND CREW CVR OUTPUT LEVEL TEST",
}

# def _has_user_tests(screen):
#     return any(
#         (t.split("::")[0].strip() if "::" in t else t.strip()) not in _GROUND_CREW_PARENTS
#         for t in screen.selected_tests
#     )

def _has_ground_crew_tests(screen):
    return any(
        (t.split("::")[0].strip() if "::" in t else t.strip()) in _GROUND_CREW_PARENTS
        for t in screen.selected_tests
    )

# ---------------------------------------------------------------------------
# Per-connector metadata
# ---------------------------------------------------------------------------

# Maps connector name → (column_offset, cvr_on_fn, cvr_off_fn, cvr_label,
#                         tx_row_offset, rx_row_offset)
# column_offset of 0 means J103 baseline — no next_column() call needed.
# tx_row_offset / rx_row_offset of 0 means baseline — no next_row() call needed.
_CONNECTOR_META = {
    "J103": (0,  STM32RelayController.set_j18_on, STM32RelayController.set_j18_off, "J18",  0,   0),
    "J104": (1,  STM32RelayController.set_j19_on, STM32RelayController.set_j19_off, "J19",  12,  50),
    "J105": (2,  STM32RelayController.set_j20_on, STM32RelayController.set_j20_off, "J20",  24,  100),
    "J106": (3,  STM32RelayController.set_j21_on, STM32RelayController.set_j21_off, "J21",  36,  150),
    "J107": (4,  STM32RelayController.set_j22_on, STM32RelayController.set_j22_off, "J22",  48,  200),
}

_CONNECTOR_ORDER = ["J103", "J104", "J105", "J106", "J107"]


# ---------------------------------------------------------------------------
# Internal: set column context for a connector (used before every test block)
# ---------------------------------------------------------------------------

def _set_col(col_off):
    """Reset offsets and apply column for this connector."""
    reset_row_offset()
    reset_column_offset()
    if col_off:
        next_column(col_off)

def _relay_reset(screen):
    """Verify CH1/APx generator OFF, then reset relays to the default state."""
    screen.check_abort()
    if not ensure_psu_channel_off(getattr(screen, "psu_owner", None), 1):
        screen.log_signal.emit("ERROR: PSU CH1 OFF could not be verified; relay reset skipped", True)
        raise RuntimeError("PSU CH1 OFF could not be verified; unsafe to reset relays")
    try:
        ensure_apx_generator_off_for_relay_reset(screen)
    except Exception as exc:
        print(
            f"[{time.strftime('%H:%M:%S')}] [APX] Relay reset precondition failed: "
            f"{type(exc).__name__}: {exc}"
        )
        screen.log_signal.emit(
            "APx generator shutdown failed; Junction Box relay reset skipped.", True,
        )
        raise RuntimeError(
            "APx generator shutdown failed; unsafe to reset Junction Box relays."
        ) from exc
    time.sleep(1)
    print(f"[{time.strftime('%H:%M:%S')}] Starting intermediate relay switching")
    screen.log_signal.emit("Switching all Relays to Default state", False)
    if STM32RelayController.send_with_retry(STM32RelayController.set_default_states):
        screen.log_signal.emit("All relays successfully set to default states", False)
    else:
        screen.log_signal.emit("ERROR: Failed to set all relays to default states", True)
        raise RuntimeError("Relay default-state reset failed - aborting test run")
    time.sleep(1)


def _has_non_ps_user_tests(screen):
    """True if any selected test is neither Ground Crew nor Power Supply."""
    for t in screen.selected_tests:
        parent = (t.split("::")[0] if "::" in t else t).strip()
        if parent not in _GROUND_CREW_PARENTS and parent != "POWER SUPPLY TEST":
            return True
    return False


def _connect_s27(screen):
    if STM32RelayController.send_with_retry(STM32RelayController.set_s27_on):
        screen.log_signal.emit("STBY SWITCH S27 successfully Connected", False)
    else:
        screen.log_signal.emit("ERROR: Failed to Connect STBY SWITCH S27", True)
    QApplication.processEvents()
    time.sleep(0.5)
    
# ---------------------------------------------------------------------------
# Single-connector NORM run
# Precondition: column context already set by caller.
# ---------------------------------------------------------------------------

def _run_norm_for_connector(screen, connector, include_ps=True):
    col_off, cvr_on, cvr_off, cvr_label, tx_row, rx_row = _CONNECTOR_META[connector]

    screen.check_abort()

    if include_ps and should_run(screen, "POWER SUPPLY TEST", None):
        _run_inspectable(screen, power_supply.run_norm)
        time.sleep(1)
        screen.check_abort()

    if should_run(screen, "USER PRIMARY INTERCOM CHANNEL TEST", "ICS VOLUME TEST"):
        _run_inspectable(screen, user_primary_ics_vol.run_norm)
        time.sleep(1)
        screen.check_abort()

    if should_run(screen, "USER PRIMARY INTERCOM CHANNEL TEST", "ICS VOLUME CONTROL TEST"):
        _run_inspectable(screen, user_primary_ics_control.run_norm)
        time.sleep(1)
        screen.check_abort()

    if should_run(screen, "USER PRIMARY INTERCOM CHANNEL TEST", "SONIC MUTE TEST"):
        _run_inspectable(screen, user_primary_ics_sonic.run_norm)
        time.sleep(1)
        screen.check_abort()

    if should_run(screen, "USER PRIMARY INTERCOM CHANNEL TEST", "TX PTT TEST"):
        _run_inspectable(screen, user_primary_tx_ptt.run_norm)
        time.sleep(1)
        screen.check_abort()

    if should_run(screen, "USER PRIVATE INTERCOM CHANNEL TEST", "ICS VOLUME TEST"):
        _run_inspectable(screen, user_private_ics_vol.run_norm)
        time.sleep(1)
        screen.check_abort()

    if should_run(screen, "USER OVERRIDE INTERCOM CHANNEL TEST", "ICS VOLUME TEST"):
        _run_inspectable(screen, user_override_ics_vol.run_norm)
        time.sleep(1)
        screen.check_abort()

    # ── CVR (relay toggling only when the CVR test is selected) ──
    if should_run(screen, "USER CVR AUDIO TEST", "CVR OUTPUT LEVEL TEST"):
        screen.log_signal.emit(
            f"Connecting the audio analyser input to CVR Connector {cvr_label}", False)
        QApplication.processEvents()
        if STM32RelayController.send_with_retry(cvr_on):
            screen.log_signal.emit(
                f"{cvr_label} successfully Connected to CVR Connector", False)
        else:
            screen.log_signal.emit(
                f"ERROR: Failed to Connect {cvr_label} to CVR Connector", True)
        QApplication.processEvents()
        time.sleep(1)
        screen.check_abort()

        user_override_cvr_output.run_norm(screen)

        screen.log_signal.emit(
            f"Disconnecting the audio analyser input to CVR Connector {cvr_label}", False)
        QApplication.processEvents()
        if STM32RelayController.send_with_retry(cvr_off):
            screen.log_signal.emit(
                f"{cvr_label} successfully Disconnected from CVR Connector", False)
        else:
            screen.log_signal.emit(
                f"ERROR: Failed to Disconnect {cvr_label} from CVR Connector", True)
        QApplication.processEvents()
        time.sleep(1)
        screen.check_abort()
        if hasattr(screen, "inspection_checkpoint"):
            screen.inspection_checkpoint()

    # ── TX ──
    reset_row_offset()
    reset_column_offset()
    if tx_row:
        next_row(tx_row)
    if should_run(screen, "USER TRANSMIT AUDIO TEST", "TX OUTPUT LEVEL TEST"):
        _run_inspectable(screen, user_transmit_tx_output.run_norm)
        time.sleep(1)
        screen.check_abort()

    # ── RX ──
    reset_row_offset()
    reset_column_offset()
    if rx_row:
        next_row(rx_row)
    if should_run(screen, "USER RECEIVE AUDIO TEST", "RX SELECTION AND MUTING TEST"):
        _run_inspectable(screen, user_recieve_rx_select.run_norm)
        time.sleep(1)
        screen.check_abort()

    # Restore column context for caller
    _set_col(col_off)


# ---------------------------------------------------------------------------
# Single-connector STBY run
# Precondition: column context already set by caller.
# ---------------------------------------------------------------------------

def _run_stby_for_connector(screen, connector, include_ps=True):
    col_off, cvr_on, cvr_off, cvr_label, tx_row, rx_row = _CONNECTOR_META[connector]

    screen.check_abort()

    if include_ps and should_run(screen, "POWER SUPPLY TEST", None):
        _run_inspectable(screen, power_supply.run_stby)
        time.sleep(1)
        screen.check_abort()

    if should_run(screen, "USER PRIMARY INTERCOM CHANNEL TEST", "ICS VOLUME TEST"):
        _run_inspectable(screen, user_primary_ics_vol.run_stby)
        time.sleep(1)
        screen.check_abort()

    if should_run(screen, "USER PRIMARY INTERCOM CHANNEL TEST", "ICS VOLUME CONTROL TEST"):
        _run_inspectable(screen, user_primary_ics_control.run_stby)
        time.sleep(1)
        screen.check_abort()

    if should_run(screen, "USER PRIMARY INTERCOM CHANNEL TEST", "SONIC MUTE TEST"):
        _run_inspectable(screen, user_primary_ics_sonic.run_stby)
        time.sleep(1)
        screen.check_abort()

    if should_run(screen, "USER PRIMARY INTERCOM CHANNEL TEST", "TX PTT TEST"):
        _run_inspectable(screen, user_primary_tx_ptt.run_stby)
        time.sleep(1)
        screen.check_abort()

    if should_run(screen, "USER PRIVATE INTERCOM CHANNEL TEST", "ICS VOLUME TEST"):
        _run_inspectable(screen, user_private_ics_vol.run_stby)
        time.sleep(1)
        screen.check_abort()

    if should_run(screen, "USER OVERRIDE INTERCOM CHANNEL TEST", "ICS VOLUME TEST"):
        _run_inspectable(screen, user_override_ics_vol.run_stby)
        time.sleep(1)
        screen.check_abort()

    # ── CVR (relay toggling only when the CVR test is selected) ──
    if should_run(screen, "USER CVR AUDIO TEST", "CVR OUTPUT LEVEL TEST"):
        screen.log_signal.emit(
            f"Connecting the audio analyser input to CVR Connector {cvr_label}", False)
        QApplication.processEvents()
        if STM32RelayController.send_with_retry(cvr_on):
            screen.log_signal.emit(
                f"{cvr_label} successfully Connected to CVR Connector", False)
        else:
            screen.log_signal.emit(
                f"ERROR: Failed to Connect {cvr_label} to CVR Connector", True)
        QApplication.processEvents()
        time.sleep(1)
        screen.check_abort()

        user_override_cvr_output.run_stby(screen)

        screen.log_signal.emit(
            f"Disconnecting the audio analyser input to CVR Connector {cvr_label}", False)
        QApplication.processEvents()
        if STM32RelayController.send_with_retry(cvr_off):
            screen.log_signal.emit(
                f"{cvr_label} successfully Disconnected from CVR Connector", False)
        else:
            screen.log_signal.emit(
                f"ERROR: Failed to Disconnect {cvr_label} from CVR Connector", True)
        QApplication.processEvents()
        time.sleep(1)
        screen.check_abort()
        if hasattr(screen, "inspection_checkpoint"):
            screen.inspection_checkpoint()

    # ── TX ──
    reset_row_offset()
    reset_column_offset()
    if tx_row:
        next_row(tx_row)
    if should_run(screen, "USER TRANSMIT AUDIO TEST", "TX OUTPUT LEVEL TEST"):
        _run_inspectable(screen, user_transmit_tx_output.run_stby)
        time.sleep(1)
        screen.check_abort()

    # ── RX ──
    reset_row_offset()
    reset_column_offset()
    if rx_row:
        next_row(rx_row)
    if should_run(screen, "USER RECEIVE AUDIO TEST", "RX SELECTION AND MUTING TEST"):
        _run_inspectable(screen, user_recieve_rx_select.run_stby)
        time.sleep(1)
        screen.check_abort()

    # Restore column context for caller
    _set_col(col_off)


# ---------------------------------------------------------------------------
# Ground-crew tests  (norm then stby, one popup each)
# ---------------------------------------------------------------------------

def _run_ground_crew(screen, mode: str, row_offset=0):
    """Run ground-crew tests for the given mode ('norm' or 'stby').
    Caller is responsible for the 'connect to any connector' popup ONCE
    before calling norm, and again before stby if needed."""
    reset_row_offset()
    reset_column_offset()
    if row_offset:
        next_row(row_offset)

    if mode == "norm":
        if should_run(screen, "GROUND CREW PRIMARY INTERCOM CHANNEL TEST", "ICS VOLUME TEST"):
            _run_inspectable(screen, ground_crew_ics_volume.run_norm)
            time.sleep(1)
            screen.check_abort()
        if should_run(screen, "GROUND CREW PRIMARY INTERCOM CHANNEL TEST", "ICS LIMITER TEST"):
            _run_inspectable(screen, ground_crew_ics_limiter.run_norm)
            time.sleep(1)
            screen.check_abort()
        if should_run(screen, "GROUND CREW PRIVATE INTERCOM CHANNEL TEST", None):
            _run_inspectable(screen, ground_crew_private.run_norm)
            time.sleep(1)
            screen.check_abort()
        if should_run(screen, "GROUND CREW OVERRIDE INTERCOM CHANNEL TEST", None):
            _run_inspectable(screen, ground_crew_override.run_norm)
            time.sleep(1)
            screen.check_abort()
        if should_run(screen, "GROUND CREW CVR OUTPUT LEVEL TEST", None):
            _run_inspectable(screen, ground_crew_cvr_output.run_norm)
            time.sleep(1)
    else:
        if should_run(screen, "GROUND CREW PRIMARY INTERCOM CHANNEL TEST", "ICS VOLUME TEST"):
            _run_inspectable(screen, ground_crew_ics_volume.run_stby)
            time.sleep(1)
            screen.check_abort()
        if should_run(screen, "GROUND CREW PRIMARY INTERCOM CHANNEL TEST", "ICS LIMITER TEST"):
            _run_inspectable(screen, ground_crew_ics_limiter.run_stby)
            time.sleep(1)
            screen.check_abort()
        if should_run(screen, "GROUND CREW PRIVATE INTERCOM CHANNEL TEST", None):
            _run_inspectable(screen, ground_crew_private.run_stby)
            time.sleep(1)
            screen.check_abort()
        if should_run(screen, "GROUND CREW OVERRIDE INTERCOM CHANNEL TEST", None):
            _run_inspectable(screen, ground_crew_override.run_stby)
            time.sleep(1)
            screen.check_abort()
        if should_run(screen, "GROUND CREW CVR OUTPUT LEVEL TEST", None):
            _run_inspectable(screen, ground_crew_cvr_output.run_stby)
            time.sleep(1)

def _run_ground_crew_configs(screen, reset_first=True):
    """Four Ground Crew configurations with the cable already connected:
    NORM/S27 OFF, STBY/S27 OFF, NORM/S27 ON (row +44), STBY/S27 ON (row +44).
    Only selected Ground Crew tests run (filtering is inside _run_ground_crew).
    reset_first: set False when relays are already at default state
    (e.g. nothing ran since the last reset), to skip the redundant reset."""

    # 1. NORMAL — S27 OFF
    if reset_first:
        _relay_reset(screen)
    else:
        screen.check_abort()   # _relay_reset normally does this
    _run_inspectable(screen, box_init.run_init_jbox)
    screen.log_signal.emit("==========GROUND CREW TESTS — NORMAL MODE (SS OFF)==========", False)
    _run_ground_crew(screen, "norm")
    screen.log_signal.emit("==========COMPLETED GROUND CREW TESTS IN NORMAL MODE (SS OFF)==========", False)

    # 2. STBY — S27 OFF
    _relay_reset(screen)
    _run_inspectable(screen, box_init.run_init_jbox_stby)
    screen.log_signal.emit("==========GROUND CREW TESTS — STANDBY MODE (SS OFF)==========", False)
    _run_ground_crew(screen, "stby")
    screen.log_signal.emit("==========COMPLETED GROUND CREW TESTS IN STANDBY MODE (SS OFF)==========", False)

    # 3. NORMAL — S27 ON
    _relay_reset(screen)
    _run_inspectable(screen, box_init.run_init_jbox)
    _connect_s27(screen)
    screen.log_signal.emit("==========GROUND CREW TESTS — NORMAL MODE (SS ON)==========", False)
    _run_ground_crew(screen, "norm", row_offset=44)
    screen.log_signal.emit("==========COMPLETED GROUND CREW TESTS IN NORMAL MODE (SS ON)==========", False)

    # 4. STBY — S27 ON
    _relay_reset(screen)
    _run_inspectable(screen, box_init.run_init_jbox_stby)
    _connect_s27(screen)
    screen.log_signal.emit("==========GROUND CREW TESTS — STANDBY MODE (SS ON)==========", False)
    _run_ground_crew(screen, "stby", row_offset=44)
    screen.log_signal.emit("==========COMPLETED GROUND CREW TESTS IN STANDBY MODE (SS ON)==========", False)
# ---------------------------------------------------------------------------
# Per-connector NORM + STBY cycle
# ---------------------------------------------------------------------------
# def _run_ground_crew_only(screen, connector):
#     """Called when ONLY ground-crew tests are selected. Runs on one connector."""

#     # ══════════════════════════════════════════
#     #  SS OFF — S27 OFF
#     # ══════════════════════════════════════════

#     # ── GROUND CREW NORM (R1) ──
#     close_apx()
#     time.sleep(0.5)
#     screen.check_abort()
#     screen.log_signal.emit("Switching all Relays to Default state", False)
#     if STM32RelayController.send_with_retry(STM32RelayController.set_default_states):
#         screen.log_signal.emit("All relays successfully set to default states", False)
#     else:
#         screen.log_signal.emit("ERROR: Failed to set all relays to default states", True)
#     time.sleep(1)
#     screen.check_abort()
#     screen.operator_event.clear()
#     screen.show_popup_signal.emit(
#         "⚠ Operator Action Required",
#         f"• Connect J63 Connector to {connector} Connector using test cable.\n",
#         _connector_image(connector), "ok", None
#     )
#     screen.operator_event.wait()
#     time.sleep(1)
#     screen.check_abort()

#     box_init.run_init_jbox(screen)
#     screen.log_signal.emit("==========GROUND CREW TESTS — NORMAL MODE (SS OFF)==========", False)
#     _run_ground_crew(screen, "norm")
#     screen.log_signal.emit("==========COMPLETED GROUND CREW TESTS IN NORMAL MODE (SS OFF)==========", False)

#     # ── GROUND CREW STBY (R1) ──
#     close_apx()
#     time.sleep(0.5)
#     screen.check_abort()
#     screen.log_signal.emit("Switching all Relays to Default state", False)
#     if STM32RelayController.send_with_retry(STM32RelayController.set_default_states):
#         screen.log_signal.emit("All relays successfully set to default states", False)
#     else:
#         screen.log_signal.emit("ERROR: Failed to set all relays to default states", True)
#     time.sleep(1)

#     box_init.run_init_jbox_stby(screen)
#     screen.log_signal.emit("==========GROUND CREW TESTS — STANDBY MODE (SS OFF)==========", False)
#     _run_ground_crew(screen, "stby")          
#     screen.log_signal.emit("==========COMPLETED GROUND CREW TESTS IN STANDBY MODE (SS OFF)==========", False)  

#     # ══════════════════════════════════════════
#     #  SS ON — S27 ON, row offset +44
#     # ══════════════════════════════════════════

#     # ── GROUND CREW NORM (R2) ──
#     close_apx()
#     time.sleep(0.5)
#     screen.check_abort()
#     screen.log_signal.emit("Switching all Relays to Default state", False)
#     if STM32RelayController.send_with_retry(STM32RelayController.set_default_states):
#         screen.log_signal.emit("All relays successfully set to default states", False)
#     else:
#         screen.log_signal.emit("ERROR: Failed to set all relays to default states", True)
#     time.sleep(1)

#     box_init.run_init_jbox(screen)
#     if STM32RelayController.send_with_retry(STM32RelayController.set_s27_on):
#         screen.log_signal.emit("STBY SWITCH S27 successfully Connected", False)
#     else:
#         screen.log_signal.emit("ERROR: Failed to Connect STBY SWITCH S27", True)
#     QApplication.processEvents()
#     time.sleep(0.5)

#     screen.log_signal.emit("==========GROUND CREW TESTS — NORMAL MODE (SS ON)==========", False)
#     _run_ground_crew(screen, "norm", row_offset=44)
#     screen.log_signal.emit("==========COMPLETED GROUND CREW TESTS IN NORMAL MODE (SS ON)==========", False)

#     # ── GROUND CREW STBY (R2) ──
#     close_apx()
#     time.sleep(0.5)
#     screen.check_abort()
#     screen.log_signal.emit("Switching all Relays to Default state", False)
#     if STM32RelayController.send_with_retry(STM32RelayController.set_default_states):
#         screen.log_signal.emit("All relays successfully set to default states", False)
#     else:
#         screen.log_signal.emit("ERROR: Failed to set all relays to default states", True)
#     time.sleep(1)

#     box_init.run_init_jbox_stby(screen)
#     if STM32RelayController.send_with_retry(STM32RelayController.set_s27_on):
#         screen.log_signal.emit("STBY SWITCH S27 successfully Connected", False)
#     else:
#         screen.log_signal.emit("ERROR: Failed to Connect STBY SWITCH S27", True)
#     QApplication.processEvents()
#     time.sleep(0.5)

#     screen.log_signal.emit("==========GROUND CREW TESTS — STANDBY MODE (SS ON)==========", False)
#     _run_ground_crew(screen, "stby", row_offset=44)
#     screen.log_signal.emit("==========COMPLETED GROUND CREW TESTS IN STANDBY MODE (SS ON)==========", False)

#     # Final relay reset
#     close_apx()
#     time.sleep(0.5)
#     screen.check_abort()
#     screen.log_signal.emit("Switching all Relays to Default state", False)
#     if STM32RelayController.send_with_retry(STM32RelayController.set_default_states):
#         screen.log_signal.emit("All relays successfully set to default states", False)
#     else:
#         screen.log_signal.emit("ERROR: Failed to set all relays to default states", True)
#     time.sleep(1)

#     # Disconnect popup — only at the very end after R2 STBY
#     screen.check_abort()
#     screen.operator_event.clear()
#     screen.show_popup_signal.emit(
#         "⚠ Operator Action Required",
#         f"• Disconnect J63 Connector from {connector} Connector using test cable.\n",
#         _connector_image(connector), "ok", None
#     )
#     screen.operator_event.wait()
#     time.sleep(1)
#     screen.check_abort()
def _run_connector_pair(screen, connector, is_first_connector, is_last_connector=False):
    """
    One connection session for a connector:
      reset → connect → [PS NORM → reset/init STBY → PS STBY]
      → [Ground Crew x4, first connector only]
      → [reset/init NORM → user NORM → reset/init STBY → user STBY]
      → reset → disconnect.
    Phases with nothing selected are skipped (including their init).
    """
    col_off = _CONNECTOR_META[connector][0]

    run_ps = should_run(screen, "POWER SUPPLY TEST", None)
    run_gc = is_first_connector and _has_ground_crew_tests(screen)
    run_user = _has_non_ps_user_tests(screen)

    if not (run_ps or run_gc or run_user):
        screen.log_signal.emit(f"No tests selected for {connector} — skipping.", False)
        return

    # ── Reset (first connector only), then connect ──
    # Later connectors were already reset at the end of the previous one.
    if is_first_connector:
        _relay_reset(screen)
    screen.check_abort()
    screen.operator_event.clear()
    screen.show_popup_signal.emit(
        "⚠ Operator Action Required",
        f"• Connect J63 Connector to {connector} Connector using test cable.\n",
        _connector_image(connector), "ok", None
    )
    screen.operator_event.wait()
    time.sleep(1)
    screen.check_abort()

    # ── Power Supply NORM + STBY (only if selected) ──
    if run_ps:
        _run_inspectable(screen, box_init.run_init_jbox)
        time.sleep(1)
        _set_col(col_off)
        _run_inspectable(screen, power_supply.run_norm)
        time.sleep(1)
        screen.check_abort()
        
        if STM32RelayController.send_with_retry(STM32RelayController.set_s24_off):
            screen.log_signal.emit("S24 successfully switched to Down Position", False)
        else:
            screen.log_signal.emit("ERROR: Failed to switch S24 to Down Position", True)
        time.sleep(0.6)

        screen.operator_event.clear()
        screen.show_popup_signal.emit(
            "⚠ Operator Action Required",
            "• Set STBY/NORMAL switch to STBY.\n",
            RESOURCES_DIR / "stby.jpeg",
            "ok",
            None,
        )

        # Wait for operator confirmation.
        screen.operator_event.wait()
        screen.check_abort()

        # Run Power Supply STBY without box initialization.
        time.sleep(1)
        _set_col(col_off)
        _run_inspectable(screen, power_supply.run_stby)
        time.sleep(1)
        screen.check_abort()

    # ── Ground Crew: four configurations, once, first connector only ──
    if run_gc:
        screen.log_signal.emit(f"========== GROUND CREW — CONNECTOR {connector} ==========", False)
        # Relays are already at default unless PS ran just before (it leaves them in STBY)
        _run_ground_crew_configs(screen, reset_first=run_ps)

    # ── Remaining user tests (PS excluded — already run above) ──
    if run_user:
        # Relays are already at default when PS/GC didn't run: the first connector
        # was reset at the top, later ones at the end of the previous session.
        if run_ps or run_gc:
            _relay_reset(screen)
        else:
            screen.check_abort()   # _relay_reset normally does this
        _run_inspectable(screen, box_init.run_init_jbox)
        time.sleep(1)
        screen.log_signal.emit(f"==========COMMENCING NORMAL MODE — {connector}==========", False)
        _set_col(col_off)
        _run_norm_for_connector(screen, connector, include_ps=False)
        screen.log_signal.emit(f"==========COMPLETED NORMAL MODE — {connector}==========", False)

        _relay_reset(screen)
        _run_inspectable(screen, box_init.run_init_jbox_stby)
        time.sleep(1)
        screen.log_signal.emit(f"==========COMMENCING STANDBY MODE — {connector}==========", False)
        _set_col(col_off)
        _run_stby_for_connector(screen, connector, include_ps=False)
        screen.log_signal.emit(f"==========COMPLETED STANDBY MODE — {connector}==========", False)

    # ── Reset and disconnect ──
    _relay_reset(screen)
    if is_last_connector:
        # _relay_reset raises on a failed/unverified sweep, so only reach this
        # assignment after the final connector's reset has been confirmed.
        screen._jbox_final_relay_reset_verified = True
    screen.check_abort()
    screen.operator_event.clear()
    screen.show_popup_signal.emit(
        "⚠ Operator Action Required",
        f"• Disconnect J63 Connector from {connector} Connector using test cable.\n",
        _connector_image(connector), "ok", None
    )
    screen.operator_event.wait()
    time.sleep(1)
    screen.check_abort()
    


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def run(screen):
    """
    Single entry point. For every selected connector (J103 → J107 order),
    one connection session per connector (see _run_connector_pair):
      1. Power Supply NORM + STBY (if selected)
      2. Ground Crew x4 configurations (first selected connector only, if selected)
      3. Remaining user tests NORM + STBY (PS and Ground Crew excluded)

    Column/row offsets are identical to the original code.
    """
    screen._jbox_final_relay_reset_verified = False
    reset_column_offset()
    reset_row_offset()

    screen.log_signal.emit("========== STARTING JUNCTION BOX TESTS ==========", False)

    selected = [c for c in _CONNECTOR_ORDER if c in screen.selected_connectors]

    if not selected:
        screen.log_signal.emit("No connectors selected — nothing to test.", True)
        return

    # Initial operator setup is done once per complete run, before the first
    # connector relay reset, Junction Box initialization, or PSU operation.
    screen.check_abort()
    screen.operator_event.clear()
    screen.check_abort()
    screen.show_popup_signal.emit(
        "⚠ Operator Action Required",
        "• Connect J61 Connector to J101 Connector using test cable.\n"
        "• Connect J62 Connector to J102 Connector using test cable.\n"
        "• Connect J64 Connector to J108 Connector using test cable.\n",
        RESOURCES_DIR / "j101.png", "ok", None
    )
    screen.operator_event.wait()
    time.sleep(1)
    screen.check_abort()

    screen.check_abort()
    screen.operator_event.clear()
    screen.check_abort()
    screen.show_popup_signal.emit(
        "⚠ Operator Action Required",
        "• Connect J65 Connector to J101 Connector using test cable.\n"
        "• Connect J66 Connector to J102 Connector using test cable.\n",
        RESOURCES_DIR / "sbj101.png", "ok", None
    )
    screen.operator_event.wait()
    time.sleep(1)
    screen.check_abort()

    screen.check_abort()
    screen.operator_event.clear()
    screen.check_abort()
    screen.show_popup_signal.emit(
        "⚠ Operator Action Required",
        "• V/UHF 1 to SPARE 2 Rotate all knobs fully CCW (Counter Clockwise) and to OUT position .\n"
        "• ADF1 to SPARE 5 Rotate all knobs fully CCW (Counter Clockwise) .\n"
        "• ICS Volume Control fully CW (Clockwise) .\n"
        "• VOS control CCW (Counter Clockwise) to HOT position .\n"
        "• STBY/NORMAL switch to NORMAL.\n"
        "• RAD PTT,SONIC and O/R are not illuminated .\n",
        RESOURCES_DIR / "alh2.png", "acknowledge", None
    )
    screen.operator_event.wait()
    time.sleep(0.5)
    screen.check_abort()

    reset_column_offset()
    reset_row_offset()

    for idx, connector in enumerate(selected):
        is_first = (idx == 0)
        is_last = (idx == len(selected) - 1)
        screen.log_signal.emit(f"========== CONNECTOR {connector} ==========", False)
        _run_connector_pair(
            screen, connector, is_first_connector=is_first,
            is_last_connector=is_last,
        )

    screen.log_signal.emit("========== ALL JUNCTION BOX TESTS COMPLETED ==========", False)


# ---------------------------------------------------------------------------
# Legacy shims
# ---------------------------------------------------------------------------

def run_norm(screen):
    """Deprecated — delegates to run()."""
    run(screen)


def run_stby(screen):
    """Deprecated — STBY is now handled inside run()."""
    pass
