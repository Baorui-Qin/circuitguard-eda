"""Case 3: verify an MCU-to-sensor I2C interface ECO and locked nets."""

from __future__ import annotations

import json
from pathlib import Path

from circuitguard.contracts import (
    EvidenceBundle,
    ExportedBoardSnapshot,
    VerdictStatus,
    verify_release_token,
)
from circuitguard.ir import CircuitIR, EcoPatch
from circuitguard.oracle_verifier import IndependentOracle
from circuitguard.oracle_verifier.topology import connections, locked

CASE_DIR = Path(__file__).resolve().parent
DEFAULT_SECRET_KEY = "circuitguard-example-key"


def run_case(secret_key: str | None = DEFAULT_SECRET_KEY) -> dict:
    baseline = CircuitIR.from_json((CASE_DIR / "baseline_ir.json").read_text(encoding="utf-8"))
    patch = EcoPatch.from_dict(json.loads((CASE_DIR / "eco_patch.json").read_text(encoding="utf-8")))
    raw_evidence = json.loads((CASE_DIR / "evidence_bundle.json").read_text(encoding="utf-8"))
    evidence = [EvidenceBundle.from_dict(item) for item in raw_evidence]
    snapshot = ExportedBoardSnapshot.from_json(
        (CASE_DIR / "board_snapshot.json").read_text(encoding="utf-8")
    )
    verdict = IndependentOracle(secret_key=secret_key).verify(
        baseline,
        patch,
        evidence_bundles=evidence,
        exported_snapshot=snapshot,
        secret_key=secret_key,
    )
    if verdict.status is not VerdictStatus.PASS or verdict.release_token is None:
        raise RuntimeError(f"interface ECO did not pass: {verdict.status.value} {verdict.violations}")
    valid, reason = verify_release_token(
        verdict.release_token,
        baseline.compute_digest(),
        patch.compute_digest(),
        secret_key=secret_key,
    )
    if not valid:
        raise RuntimeError(f"invalid release token: {reason}")

    locked_names = locked(baseline)
    before_pads = {(refdes, pad) for (refdes, pad), net in connections(baseline)[0].items()
                   if net in locked_names}
    after_pads = {(refdes, pad) for (refdes, pad), net in connections(baseline, snapshot)[0].items()
                  if net in locked_names}
    if locked_names != set(snapshot.locked_nets) or before_pads != after_pads:
        raise RuntimeError("locked-net membership was not preserved 100%")

    return {
        "case": "case3_mcu_sensor_interface_eco",
        "status": verdict.status.value,
        "release_token": verdict.release_token.token_id,
        "locked_nets": sorted(locked_names),
        "locked_net_preservation": "100%",
        "locked_pad_count": len(before_pads),
        "components_before": len(baseline.components),
        "components_after": len(snapshot.bom),
        "reopen_count": snapshot.reopen_count,
    }


if __name__ == "__main__":
    print(json.dumps(run_case(), indent=2, sort_keys=True))
