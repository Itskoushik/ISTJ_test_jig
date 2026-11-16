# Equipment Self Test PSU command audit

Scope: the Equipment Self Test call graph for the Rigol DP832 (identified by
`DP832` in `devices/power_supply.py` and the `0x1AB1:0x0E11` Rigol USB identity
in `psu/psu_helpers.py`). The attached PDF was available at the supplied path,
but its text could not be extracted in this environment. Syntax was cross-
checked against an electronically searchable DP800 Programming Guide copy.
The copy's pagination differs from the page ranges listed in the task; table
references use that searchable copy's printed page numbers, while the manual
sections and command entries are the same DP800 command system.

## Command inventory

| File and function | Exact command(s) | Guide reference | Finding | Required action |
|---|---|---|---|---|
| `psu/psu_helpers.py` `find_psu`, `find_psu_specific`; `devices/power_supply.py` `discover_power_supply` | `*IDN?` | IEEE common command; identification is also shown in Chapter 3, p. 3-2 | Valid identification query. The app matches the returned IDN text to Rigol/DP832. | Keep. |
| `psu/psu_automation.py` `_safe_set_remote`; `workers/connection_worker.py` `_initialize_psu_ch3`; same class `_background_reconnect` | `SYST:REM` | System commands, `SYSTem:REMote` | Valid documented remote-mode command/abbreviation. | Keep. |
| `psu/psu_automation.py` channel workers, `tests/self_psu.py` CH1 apply, and reconnect/setup paths | `*CLS` | IEEE common command | Valid status/error queue clear command. | Keep. |
| `psu/psu_automation.py` channel workers; `tests/self_psu.py` `_psu_ch1_apply`, CH3 recovery; `psu/psu_helpers.py` on/off helpers; `equipment_self_check_screen.py` CH3 state and cleanup; `device_monitor.py` CH3 recovery; `connection_worker.py` startup | `INST:NSEL 1`, `INST:NSEL 2`, `INST:NSEL 3`, `INST:NSEL {channel}`, `INST:NSEL {saved_channel}` | Instrument commands, pp. 2-12–2-15 | Valid; selection accepts 1, 2, or 3 and maps them to CH1, CH2, CH3. Dynamic values are the existing channel assignments. | Keep. |
| `psu/psu_automation.py` channel workers; `tests/self_psu.py` `_psu_ch1_apply`; `psu/psu_helpers.py` `turn_on_psu_channel`; `workers/connection_worker.py` startup; reconnect restoration | `SOUR1:VOLT {V}`, `SOUR2:VOLT {V}`, `SOUR3:VOLT {V}` | Source commands, pp. 2-46–2-49; DP832 channel ranges p. 2-6 | Valid channel-qualified source voltage commands. Existing values fit DP832 CH1/CH2 0–32 V and CH3 0–5.3 V. | Keep values and channel assignments. |
| Same source call sites | `SOUR1:CURR {A}`, `SOUR2:CURR {A}`, `SOUR3:CURR {A}` | Source commands, pp. 2-46–2-49; DP832 ranges p. 2-6 | Valid channel-qualified source current commands; existing values fit the DP832 channel limits. | Keep values and channel assignments. |
| `devices/device_monitor.py` `_try_reconnect_stm32` | `VOLT 5.0`, `CURR 1.0` after `INST:NSEL 3` | Source commands, pp. 2-46–2-49 | Valid selected-channel forms; the selected channel is CH3 and the settings fit its range. | Keep. |
| `psu/psu_automation.py` channel workers; `tests/self_psu.py` CH3 power cycle; `psu/psu_helpers.py` on/off helpers; `connection_worker.py`; `device_monitor.py` | `OUTP ON`, `OUTP OFF` | Output command, pp. 2-52–2-53 | Valid output command for currently selected channel. Each active call selects the channel before using the unqualified form. | Keep. |
| `equipment_self_check_screen.py` `_pre_step_ch3_and_sync`; `_force_psu_ch1_ch2_off` | `OUTP CH3,OFF`, `OUTP CH1,OFF`, `OUTP CH2,OFF` | Output command, pp. 2-52–2-53 | Valid explicit channel form; do not “correct” these comma forms. | Keep. |
| `equipment_self_check_screen.py` `_pre_step_ch3_and_sync`; `device_monitor.py` `_try_reconnect_stm32`; `device_monitor.py` CH3 recovery | `OUTP? CH3` | Output command, pp. 2-52–2-53 | Valid explicit channel query; documented response is `ON` or `OFF`. Current parser accepts `ON`/`OFF` and numeric aliases. | Keep. |
| `psu/psu_automation.py` `_raw_off_and_verify`; `psu/psu_helpers.py` `turn_off_all_psu_channels`; `device_monitor.py` CH3 recovery | `OUTP?` | Output command, pp. 2-52–2-53 | Valid query for currently selected channel; documented response is `ON` or `OFF`. The callers select the channel before query. | Keep; retain readback checks. |
| `psu/psu_automation.py` `psu_send_command` | Dynamic query dispatch: a command containing `?` is sent with `query()`; other commands use `write()` | SCPI query/write behavior | Dispatch is consistent with the listed queries and writes. However, returned empty strings on failure were treated like successful writes by callers. | Changed failure handling to raise rather than return apparent success. |
| `devices/power_supply.py` `check_current_ch1`, `check_current_ch3` (not called by the Equipment Self Test PSU workflow) | `MEAS:CURR?` after selecting CH1/CH3 | Measurement commands, pp. 2-34–2-36 | Valid selected-channel measurement query; numeric response is parsed with `float()`. | Keep; note these helpers are outside the active Equipment Self Test PSU call path. |
| `psu/psu_threads.py` `VoltageMonitorThread` (not called by the Equipment Self Test PSU workflow) | `INST:NSEL {ch}`, `MEAS:VOLT?`, `MEAS:CURR?` | Instrument selection, pp. 2-12–2-15; measurement commands, pp. 2-34–2-36 | Valid; measurement responses are scalar readings parsed with `float()`. | Keep; not part of the active Equipment Self Test PSU workflow. |
| `psu/psu_automation.py` `_raw_off_and_verify`, `psu_helpers.py` `turn_off_all_psu_channels` | Per-channel sequence: select → `OUTP OFF` → `OUTP?` | Output command, pp. 2-52–2-53 | Valid sequence and explicit readback; output query returns `ON` or `OFF`. | Keep; retain fail-closed verification. |
| `psu/psu_automation.py` `_background_reconnect` | Reconnect and restore: `SYST:REM`; `INST:NSEL 3`; `SOUR3:VOLT 5.0`; `SOUR3:CURR 1.0`; `OUTP ON`; `INST:NSEL {saved_channel}` | References above | Commands and channel values are valid. Existing code restores CH3 before continuing. | Keep sequence. |
| `workers/connection_worker.py` `_initialize_psu_ch3` | `SYST:REM`; `INST:NSEL 3`; `SOUR3:VOLT 5.0`; `SOUR3:CURR 1.0`; `OUTP ON` | References above | Commands and values are valid for DP832 CH3. | Keep sequence. |
| `main3.py` `shutdown_psu_ch3` | `INST:NSEL {ch}`; `OUTP OFF`; `OUTP?` | Instrument selection and output command, pp. 2-12–2-15 and 2-52–2-53 | Valid selection, output and readback commands. | Keep. |

The app's `SYST:LOCK ON/OFF` constants are valid (System commands, printed
p. 2-60), but no Equipment Self Test call site invokes the lock/unlock helpers.
`SOUR:VOLT?`, `SOUR:CURR?`, and `MEAS:POW?` constants likewise are not called
by this workflow. No unsupported or invalid SCPI command was confirmed in the
active Equipment Self Test PSU call graph.

## Confirmed defect and correction

`PSUAutomation.psu_send_command()` previously converted SCPI rejection,
transport failure, unavailable handle, and interrupted recovery into `""`.
That made state-changing operations indistinguishable from successful writes.
In particular, `tests/self_psu.py::_psu_ch1_apply()` logged a CH1 `PASS` after
the send layer had suppressed an error. The send layer now raises for a
rejected/failed/not-sent command; transport failures still start the existing
background reconnect attempt before propagating the failure. `_psu_ch1_apply`
logs the failure and re-raises so `SelfTestWorker` marks the test failed.
Retry count, timeout, resource ownership, and channel sequence are unchanged.

## Not confirmed / limitations

`core/psu_lifecycle.py` is not present in this checkout. No physical PSU or
VISA session was accessed. The DP832 model is inferred from the app's product
filter and USB IDs; confirm the instrument's complete `*IDN?` response on the
target setup before treating model identification as hardware-verified. Since
the attached PDF itself could not be text-extracted, confirm pagination and
the corresponding syntax in that exact edition during document review.
