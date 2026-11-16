import time
from core.paths import RESOURCES_DIR
from devices.apx_analyzer import generator_control,configure_apx
from core.excel_logger import write_self_test_excel
from core.stm32_commands import STM32RelayController
from core.tuning_workflow import set_popup_title
from devices.oscilloscope_connection import OscilloscopeConnection
from core.oscilloscope_helper import read_osc_meter,autoset_oscilloscope,set_ch1_ch2_scale_10v,_get_active_non_osc_resources
from core.test_abort import TestAbortRequested


def _run_oscilloscope_measurements(screen):
    screen.log_signal.emit("==========COMMENCING OSCILLOSCOPE SELF TEST==========", False)
    scope_passed = True

    screen.confirm_board_connected()
    screen.check_abort()   # operator may have aborted instead of clicking OK
    screen.abortable_sleep(0.5)
    screen.log_signal.emit("Configuring APX analyzer for Self test...", False)
    configure_apx(screen)
    screen.check_abort()
    screen.abortable_sleep(0.5)
    screen.log_signal.emit("Connecting Audio analyser input to J23 ", False)
    j23_ok = STM32RelayController.send_with_retry_self_test(STM32RelayController.set_j23_on)
    if j23_ok:
        screen.log_signal.emit("J23 successfully connected", False)
        screen.abortable_sleep(0.5)
    else:
        scope_passed = False
        screen.log_signal.emit("ERROR: Failed to connect J23", True)
    write_self_test_excel("F22", "CONNECTED" if j23_ok else "FAILED")
    screen.check_abort()

    screen.log_signal.emit("Connecting Audio analyser Output to S12 ", False)
    s12_ok = STM32RelayController.send_with_retry_self_test(STM32RelayController.set_s12_on)
    if s12_ok:
        screen.log_signal.emit("S12 successfully set to UP position", False)
        screen.abortable_sleep(0.5)
    else:
        scope_passed = False
        screen.log_signal.emit("ERROR: Failed to set S12 to UP position", True)
    write_self_test_excel("F19", "CONNECTED" if s12_ok else "FAILED")
    write_self_test_excel("G19", "5.00 Vrms")          # value set (uVrms)
    screen.check_abort()
    screen.abortable_sleep(0.5)
    generator_control(screen, level="5.00 Vrms", frequency=1000, gen_scale=1.0, state="ON")
    screen.check_abort()
    screen.abortable_sleep(1)
    autoset_oscilloscope(screen)
    screen.check_abort()
    screen.abortable_sleep(5)
    osc_data = read_osc_meter(screen, min_v=4.50, max_v=5.50)
    scope_passed = _write_osc_result(screen, "H19", "I19", osc_data) and scope_passed

    write_self_test_excel("G21", "10.00 Vrms")
    screen.check_abort()
    screen.abortable_sleep(0.5)
    generator_control(screen, level="10.00 Vrms", frequency=200, gen_scale=1.0, state="ON")
    screen.check_abort()
    screen.abortable_sleep(1)
    autoset_oscilloscope(screen)
    screen.check_abort()
    screen.abortable_sleep(5)
    osc_data = read_osc_meter(screen, min_v=9.50, max_v=10.50)
    scope_passed = _write_osc_result(screen, "H21", "I21", osc_data) and scope_passed

    write_self_test_excel("G23", "12.00 Vrms")
    screen.check_abort()
    screen.abortable_sleep(0.5)
    generator_control(screen, level="12.00 Vrms", frequency=3500, gen_scale=1.0, state="ON")
    screen.check_abort()
    screen.abortable_sleep(1)
    autoset_oscilloscope(screen)
    screen.check_abort()
    screen.abortable_sleep(5)
    osc_data = read_osc_meter(screen, min_v=11.50, max_v=12.50)
    scope_passed = _write_osc_result(screen, "H23", "I23", osc_data) and scope_passed

    generator_control(screen, state="OFF")

    screen.log_signal.emit("Disconnecting J23 and S12 relays...", False)
    j23_off_ok = STM32RelayController.send_with_retry_self_test(STM32RelayController.set_j23_off)
    s12_off_ok = STM32RelayController.send_with_retry_self_test(STM32RelayController.set_s12_off)
    if j23_off_ok and s12_off_ok:
        screen.log_signal.emit("J23 and S12 successfully turned OFF", False)
    else:
        scope_passed = False
        if not j23_off_ok:
            screen.log_signal.emit("ERROR: Failed to turn J23 OFF", True)
        if not s12_off_ok:
            screen.log_signal.emit("ERROR: Failed to turn S12 OFF", True)

    if scope_passed:
        screen.log_signal.emit(
            "==========SUCCESSFULLY COMPLETED OSCILLOSCOPE SELF TEST==========", False
        )
    else:
        screen.log_signal.emit(
            "==========OSCILLOSCOPE SELF TEST COMPLETED WITH FAILURES==========", True
        )


def _write_osc_result(screen, observation_cell, result_cell, osc_data):
    """Persist one scope reading and propagate its verdict to the test worker."""
    if osc_data:
        observation = osc_data["observation"]
        result = osc_data["result"]
    else:
        observation = "ERROR"
        result = "FAIL"

    write_self_test_excel(observation_cell, observation)
    write_self_test_excel(result_cell, result)
    if result.upper() != "PASS" and hasattr(screen, "_passed"):
        screen._passed = False
    return result.upper() == "PASS"


def run(screen):
    set_ch1_ch2_scale_10v(screen)
    set_popup_title("Self Oscilloscope Test")
    if not getattr(screen, "osc_conn", None) or not screen.osc_conn.is_connected():
        screen.log_signal.emit("OSC: Connecting to oscilloscope...", False)
        conn = OscilloscopeConnection()
        conn.claimed_visa_resources = _get_active_non_osc_resources(screen)
        if conn.discover_and_connect():
            screen.osc_conn = conn
            screen.log_signal.emit(
                f"OSC: Connected to {conn.identification.manufacturer} "
                f"{conn.identification.model} ✓", False
            )
        else:
            screen.log_signal.emit("⚠ OSC: Could not connect — test will be incomplete", True)

    try:
        _run_oscilloscope_measurements(screen)
    except TestAbortRequested:
        # Hardware-safety tail — the generator must not be left driving a
        # tone just because the operator cancelled mid-test. This mirrors
        # the normal end-of-test generator_control(state="OFF") call above,
        # run here instead since the abort skipped past it.
        screen.log_signal.emit("[ABORT] Oscilloscope self test cancelled — turning generator OFF...", False)
        try:
            generator_control(screen, state="OFF")
        except Exception as e:
            screen.log_signal.emit(f"[ABORT] Generator OFF failed (non-fatal): {e}", False)
        raise
