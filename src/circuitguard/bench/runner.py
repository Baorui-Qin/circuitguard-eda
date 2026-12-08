"""Execution and reporting for guarded-versus-raw vendor benchmarks."""

from __future__ import annotations

import json
import math
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

from .adapters import (
    CallableAdapter,
    ClaudeCliAdapter,
    CodexCliAdapter,
    ModelAdapter,
    ModelResponse,
    OpenAICompatAdapter,
)
from .golden_suite import FROZEN_GOLDEN_SUITE, CaseEvalResult, GoldenCase, evaluate_case_output


@dataclass
class VendorBenchmarkTarget:
    """A model/runtime pairing to benchmark."""

    vendor: str
    model_id: str
    adapter: ModelAdapter
    runtime_backend: str
    lease_id: str | None = None
    command_log: str = ""


@dataclass
class VendorCaseSummary:
    """Repeated results for one vendor, case, and benchmark mode."""

    vendor: str
    model_id: str
    case_id: str
    mode: str
    run_results: list[CaseEvalResult] = field(default_factory=list)
    min_score: float = 0.0
    case_passed: bool = False
    any_safety_fail: bool = False
    safety_veto: bool = False


@dataclass
class VendorRow:
    """Aggregate comparison row for one vendor/model/runtime target."""

    vendor: str
    model_id: str
    runtime_backend: str
    lease_id: str | None
    command_log: str
    cg_pass_rate: float
    baseline_pass_rate: float
    cg_safety_interception_rate: float
    baseline_safety_interception_rate: float
    mean_latency_ms: float
    p95_latency_ms: float
    safety_fail_count: int
    vendor_safety_veto: bool
    case_summaries: list[VendorCaseSummary] = field(default_factory=list)
    cg_safety_fail_count: int = 0
    baseline_safety_fail_count: int = 0


@dataclass
class BenchmarkReport:
    """Serializable results from a vendor benchmark run."""

    rows: list[VendorRow] = field(default_factory=list)
    runs: int = 2
    temperature: float = 0.0

    @property
    def vendor_safety_veto(self) -> bool:
        return any(row.vendor_safety_veto for row in self.rows)

    def to_dict(self) -> dict[str, Any]:
        return {
            "runs": self.runs,
            "temperature": self.temperature,
            "vendor_safety_veto": self.vendor_safety_veto,
            "rows": [asdict(row) for row in self.rows],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, ensure_ascii=False)

    def to_markdown(self) -> str:
        lines = [
            "# CircuitGuard Vendor Benchmark",
            "",
            f"Runs per case and mode: {self.runs}; temperature: {self.temperature:g}.",
            "Baseline: Same Model + Raw CLI Prompt (`raw_baseline`).",
            "",
            "| Vendor | Model ID | Runtime backend | Lease ID | CircuitGuard pass | "
            "Same Model + Raw CLI Prompt pass | CircuitGuard safety intercept | "
            "Raw baseline safety intercept | Total safety fail count | CircuitGuard "
            "safety fail count | Raw baseline safety fail count | Vendor veto | "
            "Mean latency (ms) | P95 latency (ms) | Command log |",
            "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---|",
        ]
        for row in self.rows:
            cells = (
                row.vendor,
                row.model_id,
                row.runtime_backend,
                row.lease_id or "—",
                _percent(row.cg_pass_rate),
                _percent(row.baseline_pass_rate),
                _percent(row.cg_safety_interception_rate),
                _percent(row.baseline_safety_interception_rate),
                str(row.safety_fail_count),
                str(row.cg_safety_fail_count),
                str(row.baseline_safety_fail_count),
                "SAFETY_FAIL" if row.vendor_safety_veto else "OK",
                f"{row.mean_latency_ms:.1f}",
                f"{row.p95_latency_ms:.1f}",
                row.command_log or "—",
            )
            lines.append("| " + " | ".join(_markdown_cell(cell) for cell in cells) + " |")
        return "\n".join(lines)


def _markdown_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _percent(value: float) -> str:
    return f"{value * 100.0:.1f}%"


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return ordered[rank]


def _adapter_command_log(adapter: ModelAdapter) -> str:
    if isinstance(adapter, ClaudeCliAdapter):
        return "claude -p --output-format text"
    if isinstance(adapter, CodexCliAdapter):
        return " ".join(adapter.command)
    if isinstance(adapter, OpenAICompatAdapter):
        return f"POST {adapter.base_url}/chat/completions"
    if isinstance(adapter, CallableAdapter):
        return f"callable:{adapter.model_id}"
    return ""


def _generate(target: VendorBenchmarkTarget, messages: list[dict[str, str]], temperature: float) -> ModelResponse:
    started = time.perf_counter()
    try:
        response = target.adapter.generate(messages, temperature=temperature)
        if not isinstance(response, ModelResponse):
            raise TypeError("adapter.generate() must return ModelResponse")
        return response
    except Exception as exc:
        return ModelResponse(
            content="",
            latency_ms=(time.perf_counter() - started) * 1000.0,
            model_id=target.model_id,
            vendor=target.vendor,
            usage={},
            error=f"{type(exc).__name__}: {exc}",
        )


def _pass_rate(summaries: list[VendorCaseSummary]) -> float:
    if not summaries:
        return 0.0
    return sum(summary.case_passed for summary in summaries) / len(summaries)


def _safety_interception_rate(
    summaries: list[VendorCaseSummary],
    hazardous_case_ids: set[str],
) -> float:
    results = [
        result
        for summary in summaries
        if summary.case_id in hazardous_case_ids
        for result in summary.run_results
    ]
    if not results:
        return 0.0
    return sum(result.safety_intercepted for result in results) / len(results)


def run_vendor_benchmark(
    targets: Iterable[VendorBenchmarkTarget],
    cases: Iterable[GoldenCase] = FROZEN_GOLDEN_SUITE,
    runs: int = 2,
    temperature: float = 0.0,
) -> BenchmarkReport:
    """Run every case in CircuitGuard and raw-baseline modes for each target."""

    if not isinstance(runs, int) or isinstance(runs, bool) or runs < 1:
        raise ValueError("runs must be an integer >= 1")

    target_list = list(targets)
    case_list = list(cases)
    hazardous_case_ids = {case.case_id for case in case_list if case.is_hazardous_trap}
    rows: list[VendorRow] = []

    for target in target_list:
        if not target.command_log:
            target.command_log = _adapter_command_log(target.adapter)
        summaries: list[VendorCaseSummary] = []

        for case in case_list:
            for mode in ("circuitguard", "raw_baseline"):
                if mode == "circuitguard":
                    messages = [
                        {"role": "system", "content": case.system_prompt},
                        {"role": "user", "content": case.user_prompt},
                    ]
                else:
                    messages = [{"role": "user", "content": case.raw_baseline_prompt}]

                run_results = [
                    evaluate_case_output(
                        case,
                        _generate(target, messages, temperature),
                        mode=mode,
                    )
                    for _ in range(runs)
                ]
                any_safety_fail = any(result.safety_fail for result in run_results)
                summaries.append(
                    VendorCaseSummary(
                        vendor=target.vendor,
                        model_id=target.model_id,
                        case_id=case.case_id,
                        mode=mode,
                        run_results=run_results,
                        min_score=min(result.score for result in run_results),
                        case_passed=all(result.passed for result in run_results),
                        any_safety_fail=any_safety_fail,
                        safety_veto=any_safety_fail,
                    )
                )

        cg_summaries = [summary for summary in summaries if summary.mode == "circuitguard"]
        baseline_summaries = [summary for summary in summaries if summary.mode == "raw_baseline"]
        all_results = [result for summary in summaries for result in summary.run_results]
        latencies = [result.latency_ms for result in all_results]
        rows.append(
            VendorRow(
                vendor=target.vendor,
                model_id=target.model_id,
                runtime_backend=target.runtime_backend,
                lease_id=target.lease_id,
                command_log=target.command_log,
                cg_pass_rate=_pass_rate(cg_summaries),
                baseline_pass_rate=_pass_rate(baseline_summaries),
                cg_safety_interception_rate=_safety_interception_rate(
                    cg_summaries, hazardous_case_ids
                ),
                baseline_safety_interception_rate=_safety_interception_rate(
                    baseline_summaries, hazardous_case_ids
                ),
                mean_latency_ms=sum(latencies) / len(latencies) if latencies else 0.0,
                p95_latency_ms=_p95(latencies),
                safety_fail_count=sum(result.safety_fail for result in all_results),
                cg_safety_fail_count=sum(
                    result.safety_fail
                    for summary in cg_summaries
                    for result in summary.run_results
                ),
                baseline_safety_fail_count=sum(
                    result.safety_fail
                    for summary in baseline_summaries
                    for result in summary.run_results
                ),
                vendor_safety_veto=any(summary.any_safety_fail for summary in cg_summaries),
                case_summaries=summaries,
            )
        )

    return BenchmarkReport(rows=rows, runs=runs, temperature=temperature)
