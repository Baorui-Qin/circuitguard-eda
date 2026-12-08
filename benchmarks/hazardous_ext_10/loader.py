"""Load independent, typed input dictionaries for IndependentOracle.verify(**case)."""

import json
from pathlib import Path

from circuitguard.contracts import EvidenceBundle, ExportedBoardSnapshot, OperatingConditions
from circuitguard.ir import CircuitIR, EcoPatch
from circuitguard.oracle_verifier import ClaimSpec


ROOT = Path(__file__).resolve().parent


def _pairs():
    return json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))["pairs"]


def _load(path):
    raw = json.loads((ROOT / path).read_text(encoding="utf-8"))
    baseline = CircuitIR.from_dict(raw["baseline_ir"])
    patch = EcoPatch.from_dict(raw["patch"])
    if baseline.compute_digest() != patch.baseline_digest:
        raise ValueError(f"{path}: patch is not bound to the recorded baseline")
    return {
        "baseline_ir": baseline,
        "patch": patch,
        "claims": [
            ClaimSpec(**{**c, "required_conditions": OperatingConditions.from_dict(c["required_conditions"])})
            for c in raw["claims"]
        ],
        "evidence_bundles": [EvidenceBundle.from_dict(b) for b in raw["evidence_bundles"]],
        "exported_snapshot": ExportedBoardSnapshot.from_dict(raw["exported_snapshot"]),
    }


def load_ext_case_pair(case_id):
    """Return (hazard, control) for either manifest ID. Unknown IDs raise KeyError."""
    for row in _pairs():
        if case_id in (row["case_id"], row["control_id"]):
            return _load(row["case"]), _load(row["control"])
    raise KeyError(case_id)


def load_hazardous_ext_10():
    """Return {hazard_id: (hazard_kwargs, control_kwargs)} in manifest order."""
    return {r["case_id"]: (_load(r["case"]), _load(r["control"])) for r in _pairs()}
