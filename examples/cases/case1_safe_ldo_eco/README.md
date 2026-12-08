# Case 1 — Safe LDO ECO

This case verifies a fully evidenced `AMS1117-3.3` → `ME6211C33M5G-N` replacement, checks a 10/10 cold reopen, and applies the ECO through the CLI.

The baseline uses stable logical pad aliases for the regulator so locked-net membership can be compared across the package change. The replacement's `SOT-23-5` package table is authoritative for physical pads.

## Run

```powershell
$env:PYTHONPATH = "src"
python examples/cases/case1_safe_ldo_eco/run_case.py
```

Expected: `PASS`, a valid release token, `cold_reopen = 10/10`, `mutated = true`, and four generated artifacts in a temporary output directory.

## CLI

```powershell
python -m circuitguard.cli eco `
  --baseline examples/cases/case1_safe_ldo_eco/baseline_ir.json `
  --patch examples/cases/case1_safe_ldo_eco/eco_patch.json `
  --evidence examples/cases/case1_safe_ldo_eco/evidence_bundle.json `
  --snapshot examples/cases/case1_safe_ldo_eco/board_snapshot.json `
  --apply --out .tmp/case1 --reopen-count 10 --secret-key circuitguard-example-key
```
