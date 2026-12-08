# Case 4 — MCU sensor board forward design

This case forward-synthesizes a `CH32V203C8T6` + `SHT30-DIS-B` board with I²C, UART, Type-C 5 V power/ESD, a 3.3 V LDO, and decoupling constrained to 3.0 mm.

`run_case.py` exports the standard JSON/CSV bundle, converts the synthesized design to `CircuitIR`, and runs the independent oracle's Type-C CC and regulator-port invariants.

## Run

```powershell
$env:PYTHONPATH = "src"
python examples/cases/case4_mcu_sensor_board_forward_design/run_case.py
```

Expected: `oracle_status = PASS`, `power_rail_pass = true`, independent `R_CC1` / `R_CC2` sinks, and all requested export files present.
