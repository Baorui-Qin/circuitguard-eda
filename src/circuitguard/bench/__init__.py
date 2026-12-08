"""Public benchmark API for CircuitGuard EDA."""

from .adapters import (
    AnthropicCompatAdapter,
    CallableAdapter,
    ClaudeCliAdapter,
    CodexCliAdapter,
    ModelAdapter,
    ModelResponse,
    OpenAICompatAdapter,
)
from .golden_suite import (
    CORRECTED_V03_SUITE,
    FROZEN_GOLDEN_SUITE,
    REPAIR_ERROR_CODES,
    CaseEvalResult,
    GoldenCase,
    RepairDiagnosis,
    build_repair_prompt,
    diagnose_repair_need,
    evaluate_case_output,
    extract_json_payload,
    has_decision_approval_lock,
    has_explicit_approval_signal,
)
from .ood_triplets import (
    COUNTERFACTUAL_OOD_V04_SUITE,
    OOD_CASE_REQUIRED_ENTITIES,
    evaluate_ood_triplets,
)
from .retriever import retrieve_engineering_context
from .runner import (
    BenchmarkReport,
    VendorBenchmarkTarget,
    VendorCaseSummary,
    VendorRow,
    run_vendor_benchmark,
)
from .symbolic_precheck import SymbolicPrecheckReport, compute_symbolic_precheck

__all__ = [
    "AnthropicCompatAdapter",
    "BenchmarkReport",
    "CallableAdapter",
    "CaseEvalResult",
    "ClaudeCliAdapter",
    "CodexCliAdapter",
    "CORRECTED_V03_SUITE",
    "FROZEN_GOLDEN_SUITE",
    "GoldenCase",
    "ModelAdapter",
    "ModelResponse",
    "OpenAICompatAdapter",
    "REPAIR_ERROR_CODES",
    "RepairDiagnosis",
    "VendorBenchmarkTarget",
    "VendorCaseSummary",
    "VendorRow",
    "SymbolicPrecheckReport",
    "compute_symbolic_precheck",
    "COUNTERFACTUAL_OOD_V04_SUITE",
    "OOD_CASE_REQUIRED_ENTITIES",
    "evaluate_ood_triplets",
    "build_repair_prompt",
    "diagnose_repair_need",
    "evaluate_case_output",
    "extract_json_payload",
    "has_decision_approval_lock",
    "has_explicit_approval_signal",
    "retrieve_engineering_context",
    "run_vendor_benchmark",
]
