# Case 2 — Hazardous datasheet veto

This case combines two independent hazards:

1. `TYPICAL_ONLY` evidence at 25 °C with no guaranteed `-40..85 °C` coverage.
2. A mirrored TOP-side footprint (`CW`) that disagrees with the datasheet's `Q2` / `CCW` orientation.

The oracle must return `FAIL` (with additional `NeedEvidence` records), issue no release token, and leave the baseline byte-for-byte unchanged even when `--apply` is requested.

## Run

```powershell
$env:PYTHONPATH = "src"
python examples/cases/case2_hazardous_datasheet_veto/run_case.py
```

Expected: `status = FAIL`, `release_token = null`, `mutated = false`, equal before/after digests, and CLI exit code `2`.
