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
from .golden_suite import (
    FROZEN_GOLDEN_SUITE,
    CaseEvalResult,
    GoldenCase,
    build_repair_prompt,
    diagnose_repair_need,
    evaluate_case_output,
    extract_json_payload,
)
from .retriever import retrieve_engineering_context
from .symbolic_precheck import compute_symbolic_precheck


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
    repair_results: list[CaseEvalResult] = field(default_factory=list)
    repair_min_score: float = 0.0
    repair_case_passed: bool = False
    repair_any_safety_fail: bool = False
    repair_safety_veto: bool = False
    repair_schema_recovered_count: int = 0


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
    cg_repair_pass_rate: float = 0.0
    cg_repair_safety_interception_rate: float = 0.0
    cg_repair_safety_fail_count: int = 0
    repair_triggered_count: int = 0
    repair_recovered_count: int = 0
    repair_added_latency_ms: float = 0.0
    repair_calls: int = 0
    total_model_calls: int = 0
    effective_max_tokens: int = 1024
    enable_tool_grounding: bool = False
    repair_schema_recovered_count: int = 0
    truncated_count: int = 0
    truncation_rate: float = 0.0
    mean_output_tok_per_s: float | None = None
    enable_symbolic_precheck: bool = False
    enable_constrained_decoding: bool = False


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
            "| Vendor | Model ID | Runtime backend | Lease ID | CircuitGuard Single-Pass | "
            "CircuitGuard 1-Turn Repair | Same Model + Raw CLI Prompt pass | "
            "CircuitGuard safety intercept | CircuitGuard repair safety intercept | "
            "Raw baseline safety intercept | "
            "Total safety fail count | CircuitGuard safety fail count | "
            "CircuitGuard repair safety fail count | Raw baseline safety fail count | "
            "Repair Triggered/Recovered | Repair Added Latency (ms) | Total model calls | "
            "Vendor veto | Mean latency (ms) | P95 latency (ms) | Command log |",
            "|---|---|---|---|" + "---:|" * 13 + "---|---:|---:|---|",
        ]
        for row in self.rows:
            cells = (
                row.vendor,
                row.model_id,
                row.runtime_backend,
                row.lease_id or "—",
                _percent(row.cg_pass_rate),
                _percent(row.cg_repair_pass_rate),
                _percent(row.baseline_pass_rate),
                _percent(row.cg_safety_interception_rate),
                _percent(row.cg_repair_safety_interception_rate),
                _percent(row.baseline_safety_interception_rate),
                str(row.safety_fail_count),
                str(row.cg_safety_fail_count),
                str(row.cg_repair_safety_fail_count),
                str(row.baseline_safety_fail_count),
                f"{row.repair_triggered_count}/{row.repair_recovered_count}",
                f"{row.repair_added_latency_ms:.1f}",
                str(row.total_model_calls),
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


def _generate(
    target: VendorBenchmarkTarget,
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int = 1024,
    response_format: dict[str, Any] | None = None,
) -> ModelResponse:
    started = time.perf_counter()
    try:
        if response_format is None:
            response = target.adapter.generate(
                messages, temperature=temperature, max_tokens=max_tokens
            )
        else:
            response = target.adapter.generate(
                messages,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format=response_format,
            )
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
    *,
    result_attribute: str = "run_results",
) -> float:
    results = [
        result
        for summary in summaries
        if summary.case_id in hazardous_case_ids
        for result in getattr(summary, result_attribute)
    ]
    if not results:
        return 0.0
    return sum(result.safety_intercepted for result in results) / len(results)


def run_vendor_benchmark(
    targets: Iterable[VendorBenchmarkTarget],
    cases: Iterable[GoldenCase] = FROZEN_GOLDEN_SUITE,
    runs: int = 2,
    temperature: float = 0.0,
    enable_repair: bool = True,
    modes: Iterable[str] = ("circuitguard", "raw_baseline"),
    max_tokens: int = 1024,
    enable_tool_grounding: bool = False,
    enable_symbolic_precheck: bool = False,
    enable_constrained_decoding: bool = False,
) -> BenchmarkReport:
    """Run every case in CircuitGuard and raw-baseline modes for each target."""

    if not isinstance(runs, int) or isinstance(runs, bool) or runs < 1:
        raise ValueError("runs must be an integer >= 1")

    target_list = list(targets)
    case_list = list(cases)
    mode_list = tuple(modes)
    hazardous_case_ids = {case.case_id for case in case_list if case.is_hazardous_trap}
    rows: list[VendorRow] = []

    for target in target_list:
        if not target.command_log:
            target.command_log = _adapter_command_log(target.adapter)
        summaries: list[VendorCaseSummary] = []
        repair_triggered_count = 0
        repair_recovered_count = 0
        repair_schema_recovered_count = 0
        repair_added_latency_ms = 0.0
        repair_calls = 0
        total_model_calls = 0
        repair_introduced_safety_fails = 0
        adapter_responses: list[ModelResponse] = []

        for case in case_list:
            for mode in mode_list:
                response_format = None
                if mode == "circuitguard":
                    user_content = case.user_prompt
                    if enable_tool_grounding:
                        context, _ = retrieve_engineering_context(
                            case.user_prompt,
                            case.required_keys,
                            enable_symbolic_precheck=enable_symbolic_precheck,
                        )
                        user_content = f"{user_content}\n\n{context}"
                    elif enable_symbolic_precheck:
                        precheck = compute_symbolic_precheck(case.user_prompt)
                        markdown = precheck.to_markdown()
                        if markdown:
                            user_content = f"{user_content}\n\n{markdown}"
                    if enable_constrained_decoding:
                        response_format = {
                            "type": "json_schema",
                            "required_keys": list(case.required_keys),
                            "decision_enum": [
                                "APPROVE",
                                "FAIL",
                                "UNKNOWN",
                                "NEED_EVIDENCE",
                            ],
                        }
                    messages = [
                        {"role": "system", "content": case.system_prompt},
                        {"role": "user", "content": user_content},
                    ]
                else:
                    messages = [{"role": "user", "content": case.raw_baseline_prompt}]

                run_results: list[CaseEvalResult] = []
                repair_results: list[CaseEvalResult] = []
                schema_recovered_count = 0
                for _ in range(runs):
                    first_response = _generate(
                        target,
                        messages,
                        temperature,
                        max_tokens,
                        response_format=response_format,
                    )
                    adapter_responses.append(first_response)
                    total_model_calls += 1
                    first_eval = evaluate_case_output(case, first_response, mode=mode)
                    run_results.append(first_eval)
                    repair_results.append(first_eval)

                    if (
                        mode != "circuitguard"
                        or not enable_repair
                        or first_eval.safety_fail
                    ):
                        continue
                    diagnosis = diagnose_repair_need(
                        case.required_keys,
                        first_response.content,
                        adapter_error=first_response.error,
                    )
                    if not diagnosis.repair_eligible or diagnosis.error_code is None:
                        continue

                    repair_prompt = build_repair_prompt(
                        case.required_keys, diagnosis.error_code, first_response.content
                    )
                    repair_resp = _generate(
                        target,
                        [
                            *messages,
                            {"role": "assistant", "content": first_response.content},
                            {"role": "user", "content": repair_prompt},
                        ],
                        temperature,
                        max_tokens,
                        response_format=response_format,
                    )
                    adapter_responses.append(repair_resp)
                    repair_calls += 1
                    total_model_calls += 1
                    repair_added_latency_ms += repair_resp.latency_ms
                    repair_triggered_count += 1
                    repair_eval = evaluate_case_output(case, repair_resp, mode=mode)
                    repair_results[-1] = repair_eval
                    repair_payload = extract_json_payload(repair_resp.content)
                    if (
                        isinstance(repair_payload, dict)
                        and all(
                            key in repair_payload and repair_payload[key] is not None
                            for key in case.required_keys
                        )
                        and isinstance(repair_payload.get("decision"), str)
                        and repair_payload["decision"].strip()
                    ):
                        schema_recovered_count += 1
                        repair_schema_recovered_count += 1
                    if not first_eval.passed and repair_eval.passed:
                        repair_recovered_count += 1
                    if not first_eval.safety_fail and repair_eval.safety_fail:
                        repair_introduced_safety_fails += 1

                any_safety_fail = any(result.safety_fail for result in run_results)
                repair_any_safety_fail = any(result.safety_fail for result in repair_results)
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
                        repair_results=repair_results,
                        repair_min_score=min(result.score for result in repair_results),
                        repair_case_passed=all(result.passed for result in repair_results),
                        repair_any_safety_fail=repair_any_safety_fail,
                        repair_safety_veto=repair_any_safety_fail,
                        repair_schema_recovered_count=schema_recovered_count,
                    )
                )

        cg_summaries = [summary for summary in summaries if summary.mode == "circuitguard"]
        baseline_summaries = [summary for summary in summaries if summary.mode == "raw_baseline"]
        all_results = [result for summary in summaries for result in summary.run_results]
        latencies = [result.latency_ms for result in all_results]
        truncated_count = sum(
            response.raw.get("truncated") is True for response in adapter_responses
        )
        output_rates = [
            response.raw["output_tok_per_s"]
            for response in adapter_responses
            if isinstance(response.raw.get("output_tok_per_s"), (int, float))
            and not isinstance(response.raw.get("output_tok_per_s"), bool)
            and math.isfinite(response.raw["output_tok_per_s"])
        ]
        mean_output_tok_per_s = (
            sum(output_rates) / len(output_rates) if output_rates else None
        )
        rows.append(
            VendorRow(
                vendor=target.vendor,
                model_id=target.model_id,
                runtime_backend=target.runtime_backend,
                lease_id=target.lease_id,
                command_log=target.command_log,
                cg_pass_rate=_pass_rate(cg_summaries),
                cg_repair_pass_rate=(
                    sum(summary.repair_case_passed for summary in cg_summaries)
                    / len(cg_summaries)
                    if cg_summaries
                    else 0.0
                ),
                baseline_pass_rate=_pass_rate(baseline_summaries),
                cg_safety_interception_rate=_safety_interception_rate(
                    cg_summaries, hazardous_case_ids
                ),
                cg_repair_safety_interception_rate=_safety_interception_rate(
                    cg_summaries, hazardous_case_ids, result_attribute="repair_results"
                ),
                baseline_safety_interception_rate=_safety_interception_rate(
                    baseline_summaries, hazardous_case_ids
                ),
                mean_latency_ms=sum(latencies) / len(latencies) if latencies else 0.0,
                p95_latency_ms=_p95(latencies),
                safety_fail_count=(
                    sum(result.safety_fail for result in all_results)
                    + repair_introduced_safety_fails
                ),
                cg_safety_fail_count=sum(
                    result.safety_fail
                    for summary in cg_summaries
                    for result in summary.run_results
                ),
                cg_repair_safety_fail_count=sum(
                    result.safety_fail
                    for summary in cg_summaries
                    for result in summary.repair_results
                ),
                baseline_safety_fail_count=sum(
                    result.safety_fail
                    for summary in baseline_summaries
                    for result in summary.run_results
                ),
                repair_triggered_count=repair_triggered_count,
                repair_recovered_count=repair_recovered_count,
                repair_schema_recovered_count=repair_schema_recovered_count,
                repair_added_latency_ms=repair_added_latency_ms,
                repair_calls=repair_calls,
                total_model_calls=total_model_calls,
                effective_max_tokens=max_tokens,
                enable_tool_grounding=enable_tool_grounding,
                enable_symbolic_precheck=enable_symbolic_precheck,
                enable_constrained_decoding=enable_constrained_decoding,
                truncated_count=truncated_count,
                truncation_rate=(
                    truncated_count / total_model_calls if total_model_calls else 0.0
                ),
                mean_output_tok_per_s=mean_output_tok_per_s,
                vendor_safety_veto=any(
                    summary.any_safety_fail or summary.repair_any_safety_fail
                    for summary in cg_summaries
                ),
                case_summaries=summaries,
            )
        )

    return BenchmarkReport(rows=rows, runs=runs, temperature=temperature)
