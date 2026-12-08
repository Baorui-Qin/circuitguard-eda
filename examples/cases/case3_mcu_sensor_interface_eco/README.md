# Case 3 — MCU sensor interface ECO

This case remaps `CH32V203C8T6` I2C pins and adds an `SHT30-DIS-B` module with Basic 4.7 kΩ pull-ups and 100 nF decoupling. The oracle verifies the package tables, topology, power rail, exported netlist/BOM, and locked-net invariance.

The sensor module uses local `VCC_3V3_SENS` / `GND_SENS` aliases. This keeps the immutable `GND`, `VBUS_5V`, `VCC_3V3`, and `NRST` pad membership unchanged, as required by the independent oracle.

## Run

```powershell
$env:PYTHONPATH = "src"
python examples/cases/case3_mcu_sensor_interface_eco/run_case.py
```

Expected: `PASS`, a valid release token, and `locked_net_preservation = 100%`.
