"""Public release gate and isolated ECO execution entry points."""

from pathlib import Path
from typing import Any

from ..contracts.verdict import ReleaseToken
from ..ir.circuit_ir import CircuitIR
from ..ir.eco_patch import EcoPatch
from .eco_executor import EcoExecutor, ExecutionResult, LockedNetViolationError
from .token_gate import ReleaseTokenError, require_valid_release_token


def apply_eco(
    baseline: CircuitIR,
    patch: EcoPatch,
    *,
    post_patch_ir: CircuitIR | None = None,
    release_token: ReleaseToken | dict[str, Any] | None = None,
    output_dir: str | Path | None = None,
    secret_key: str | None = None,
    live_eda: bool = False,
) -> ExecutionResult:
    """Apply an ECO in memory, or through the optional live EDA integration."""
    executor = EcoExecutor(secret_key=secret_key)
    result = executor.execute_patch_safe(
        baseline,
        patch,
        release_token,
        live_eda=live_eda,
        output_dir=output_dir,
    )
    if (result.success and post_patch_ir is not None and
            result.mutated_ir.compute_digest() != post_patch_ir.compute_digest()):
        return ExecutionResult(
            success=False,
            level=result.level,
            project_id=result.project_id,
            baseline_digest=result.baseline_digest,
            patch_digest=result.patch_digest,
            error="post_patch_ir does not match executed ECO result",
        )
    return result


__all__ = [
    "ReleaseTokenError", "require_valid_release_token", "LockedNetViolationError",
    "ExecutionResult", "EcoExecutor", "apply_eco",
]
