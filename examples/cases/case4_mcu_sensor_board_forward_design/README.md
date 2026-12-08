# Case 4 — MCU sensor board forward design

This case forward-synthesizes a `CH32V203C8T6` + `SHT30-DIS-B` board with I²C, UART, Type-C 5 V power/ESD, a 3.3 V LDO, and decoupling constrained to 3.0 mm.

`run_case.py` exports the standard JSON/CSV bundle, converts the synthesized design to `CircuitIR`, and runs the independent oracle's Type-C CC and regulator-port invariants.

## Run

```powershell
$env:PYTHONPATH = "src"
python examples/cases/case4_mcu_sensor_board_forward_design/run_case.py
```

Expected: `oracle_status = PASS`, `power_rail_pass = true`, independent `R_CC1` / `R_CC2` sinks, and all requested export files present. Offline mode returns `status = metadata_only` and `delivered = false`; its JSON/CSV metadata is not a fabricated board delivery.

## Live LCEDA Pro delivery

```powershell
$env:PYTHONPATH = "src"
python examples/cases/case4_mcu_sensor_board_forward_design/run_case.py --live-eda --cold-reopen-runs 10
```

Live mode invokes the LCEDA Pro exporter, writes `live_export_report.json`, and verifies all four delivery gates: non-empty parseable `.eprj3`/Gerber/BOM/CPL artifacts, zero-ERC/DRC failures, at least one deterministic cold reopen, and normalized BOM/netlist equivalence to the synthesized design. A passing run returns `status = live_eda_delivered` and `delivered = true`. Any failed gate returns `delivered = false`, its error code (for example `DESIGN_MISMATCH`), and verification reasons; the script exits with code `2`.

Use `--no-autoroute` to request an unrouted live PCB. The same options are available through the CLI:

```powershell
python -m circuitguard.cli design --live-eda --cold-reopen-runs 10 --out design_output --format json
```

The CLI also exits with code `2` when live delivery verification fails.
