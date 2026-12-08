# Case 5 — DFM and Basic Parts autofix

The seeded board contains narrow trace width, tight trace spacing, tight component clearance, a narrow mask dam, silkscreen overlap, an uncapped via-in-pad, three swappable Extended passives, and one locked Extended regulator that must remain untouched.

The repair runs through a safety gate that re-checks every BOM swap with `BasicPartsSolver`. Expected result: all six geometry/via errors are repaired, `C999001`/`C999002`/`C999003` become `C23186`/`C14663`/`C15850`, feeder fees drop from **$12.00 to $3.00**, `U_LOCK` is vetoed, and netlist connectivity is unchanged.

## Run

```powershell
$env:PYTHONPATH = "src"
python examples/cases/case5_dfm_and_basic_parts_autofix/run_case.py
```

The script writes `repaired_board.json`, `dfm_report.json`, and `dfm_report.md` to a temporary output directory.
