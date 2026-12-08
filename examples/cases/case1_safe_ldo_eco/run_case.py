"""Case 1: verify, cold-reopen, and apply a safe LDO replacement ECO."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile

from circuitguard.cli import main as cli_main
from circuitguard.contracts import (
    EvidenceBundle,
    ExportedBoardSnapshot,
    VerdictStatus,
    verify_release_token,
)
from circuitguard.ir import CircuitIR, EcoPatch
from circuitguard.oracle_verifier import IndependentOracle

CASE_DIR = Path(__file__).resolve().parent
DEFAULT_SECRET_KEY = "circuitguard-example-key"


def run_case(output_dir=None, secret_key: str | None = DEFAULT_SECRET_KEY) -> dict:
    baseline_path = CASE_DIR / "baseline_ir.json"
    baseline_bytes = baseline_path.read_bytes()
    baseline = CircuitIR.from_json(baseline_bytes.decode("utf-8"))
    patch = EcoPatch.from_dict(json.loads((CASE_DIR / "eco_patch.json").read_text(encoding="utf-8")))
    evidence = EvidenceBundle.from_dict(
        json.loads((CASE_DIR / "evidence_bundle.json").read_text(encoding="utf-8"))
    )
    snapshot = ExportedBoardSnapshot.from_json(
        (CASE_DIR / "board_snapshot.json").read_text(encoding="utf-8")
    )
    oracle = IndependentOracle(secret_key=secret_key)
    verdict = oracle.verify(
        baseline,
        patch,
        evidence_bundles=[evidence],
        exported_snapshot=snapshot,
        secret_key=secret_key,
    )
    if verdict.status is not VerdictStatus.PASS or verdict.release_token is None:
        raise RuntimeError(f"safe ECO did not pass: {verdict.status.value} {verdict.violations}")
    valid, reason = verify_release_token(
        verdict.release_token,
        baseline.compute_digest(),
        patch.compute_digest(),
        secret_key=secret_key,
    )
    if not valid:
        raise RuntimeError(f"invalid release token: {reason}")

    reopen_passes = 0
    for _ in range(10):
        reopened = oracle.verify(
            baseline,
            patch,
            evidence_bundles=[evidence],
            exported_snapshot=snapshot,
            secret_key=secret_key,
        )
        if reopened.status is VerdictStatus.PASS and reopened.release_token is not None:
            reopen_passes += 1
    if reopen_passes != 10:
        raise RuntimeError(f"cold reopen check passed only {reopen_passes}/10")

    out = Path(output_dir) if output_dir else Path(tempfile.mkdtemp(prefix="cg-case1-"))
    command = [
        "eco",
        "--baseline", str(baseline_path),
        "--patch", str(CASE_DIR / "eco_patch.json"),
        "--evidence", str(CASE_DIR / "evidence_bundle.json"),
        "--snapshot", str(CASE_DIR / "board_snapshot.json"),
        "--apply",
        "--out", str(out),
        "--reopen-count", "10",
        "--format", "json",
    ]
    if secret_key is not None:
        command.extend(["--secret-key", secret_key])
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        exit_code = cli_main(command)
    if exit_code != 0:
        raise RuntimeError(f"ECO apply failed with exit {exit_code}: {stdout.getvalue()}")
    applied = json.loads(stdout.getvalue())
    post_patch = CircuitIR.from_json((out / "post_patch_ir.json").read_text(encoding="utf-8"))
    if post_patch.compute_digest() == baseline.compute_digest():
        raise RuntimeError("ECO apply did not change the circuit digest")
    if baseline_path.read_bytes() != baseline_bytes:
        raise RuntimeError("baseline IR file was mutated")

    return {
        "case": "case1_safe_ldo_eco",
        "status": verdict.status.value,
        "release_token": verdict.release_token.token_id,
        "baseline_digest": baseline.compute_digest(),
        "post_patch_digest": post_patch.compute_digest(),
        "cold_reopen": f"{reopen_passes}/10",
        "mutated": applied["mutated"],
        "output_dir": str(out),
        "output_paths": applied["output_paths"],
    }


if __name__ == "__main__":
    print(json.dumps(run_case(), indent=2, sort_keys=True))
