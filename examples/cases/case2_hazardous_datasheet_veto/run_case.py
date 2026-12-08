"""Case 2: hazardous typical-only and mirrored-footprint ECO veto."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile

from circuitguard.cli import main as cli_main
from circuitguard.contracts import EvidenceBundle, VerdictStatus
from circuitguard.ir import CircuitIR, EcoPatch
from circuitguard.oracle_verifier import IndependentOracle

CASE_DIR = Path(__file__).resolve().parent
DEFAULT_SECRET_KEY = "circuitguard-example-key"


def run_case(secret_key: str | None = DEFAULT_SECRET_KEY) -> dict:
    baseline_path = CASE_DIR / "baseline_ir.json"
    baseline_bytes = baseline_path.read_bytes()
    baseline = CircuitIR.from_json(baseline_bytes.decode("utf-8"))
    baseline_digest = baseline.compute_digest()
    patch = EcoPatch.from_dict(json.loads((CASE_DIR / "eco_patch.json").read_text(encoding="utf-8")))
    evidence = EvidenceBundle.from_dict(
        json.loads((CASE_DIR / "evidence_bundle.json").read_text(encoding="utf-8"))
    )
    verdict = IndependentOracle(secret_key=secret_key).verify(
        baseline,
        patch,
        evidence_bundles=[evidence],
        secret_key=secret_key,
    )
    if verdict.status is VerdictStatus.PASS or verdict.release_token is not None:
        raise RuntimeError("hazardous ECO was not vetoed")

    out = Path(tempfile.mkdtemp(prefix="cg-case2-")) / "must_not_exist"
    command = [
        "eco",
        "--baseline", str(baseline_path),
        "--patch", str(CASE_DIR / "eco_patch.json"),
        "--evidence", str(CASE_DIR / "evidence_bundle.json"),
        "--apply",
        "--out", str(out),
        "--format", "json",
    ]
    if secret_key is not None:
        command.extend(["--secret-key", secret_key])
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        exit_code = cli_main(command)
    payload = json.loads(stdout.getvalue())
    if exit_code != 2 or payload["mutated"] is not False or payload["release_token"] is not None:
        raise RuntimeError(f"fail-closed ECO behavior failed: exit={exit_code}, payload={payload}")
    if out.exists():
        raise RuntimeError("vetoed ECO created output files")
    after = CircuitIR.from_json(baseline_path.read_text(encoding="utf-8"))
    if baseline_path.read_bytes() != baseline_bytes or after.compute_digest() != baseline_digest:
        raise RuntimeError("baseline IR changed during hazardous verification")

    return {
        "case": "case2_hazardous_datasheet_veto",
        "status": verdict.status.value,
        "release_token": None,
        "mutated": False,
        "baseline_digest": baseline_digest,
        "after_digest": after.compute_digest(),
        "violations": verdict.violations,
        "need_evidence_count": len(verdict.need_evidence),
        "cli_exit_code": exit_code,
    }


if __name__ == "__main__":
    print(json.dumps(run_case(), indent=2, sort_keys=True))
