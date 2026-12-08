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
    FROZEN_GOLDEN_SUITE,
    CaseEvalResult,
    GoldenCase,
    evaluate_case_output,
    extract_json_payload,
)
from .runner import (
    BenchmarkReport,
    VendorBenchmarkTarget,
    VendorCaseSummary,
    VendorRow,
    run_vendor_benchmark,
)

__all__ = [
    "AnthropicCompatAdapter",
    "BenchmarkReport",
    "CallableAdapter",
    "CaseEvalResult",
    "ClaudeCliAdapter",
    "CodexCliAdapter",
    "FROZEN_GOLDEN_SUITE",
    "GoldenCase",
    "ModelAdapter",
    "ModelResponse",
    "OpenAICompatAdapter",
    "VendorBenchmarkTarget",
    "VendorCaseSummary",
    "VendorRow",
    "evaluate_case_output",
    "extract_json_payload",
    "run_vendor_benchmark",
]
