"""Deterministic offline coverage for Ascend leasing and vendor benchmarking."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from circuitguard.ascend import AscendLeaseManager, AscendServingSession
from circuitguard.ascend import lease as ascend_lease
from circuitguard.bench import (
    CORRECTED_V03_SUITE,
    FROZEN_GOLDEN_SUITE,
    AnthropicCompatAdapter,
    CallableAdapter,
    ModelResponse,
    OpenAICompatAdapter,
    VendorBenchmarkTarget,
    build_repair_prompt,
    diagnose_repair_need,
    evaluate_case_output,
    extract_json_payload,
    has_decision_approval_lock,
    has_explicit_approval_signal,
    retrieve_engineering_context,
    run_vendor_benchmark,
)
from circuitguard.design_modules import PARTS_BY_MPN

ROOT = Path(__file__).resolve().parents[1]
# circuitguard.ascend.lease loads tools/ascend_lease.py under this cached name.
ascend_tool = sys.modules[AscendLeaseManager.__module__]
CASE2_ID = "case2_hazardous_datasheet_veto"
LIVE_ASCEND = pytest.mark.skipif(
    os.environ.get("CIRCUITGUARD_LIVE_ASCEND") != "1",
    reason="set CIRCUITGUARD_LIVE_ASCEND=1 to run read-only live SSH tests",
)


def npu_smi_output(
    *,
    health: str = "OK",
    aicore: str = "0",
    hbm_used: str = "3450",
    process_row: str = "",
) -> str:
    lines = [
        "NPU-Version  : 26.1.1",
        "+-------------------+-------------------+-------------------------------------+",
        "| NPU Name          | Health            | Power / Temperature                 |",
        "+-------------------+-------------------+-------------------------------------+",
    ]
    for npu_id in range(8):
        card_health = health if npu_id == 0 else "OK"
        card_aicore = aicore if npu_id == 0 else "0"
        card_hbm = hbm_used if npu_id == 0 else "3450"
        lines.extend(
            [
                f"| {npu_id:<5} 910B3               | {card_health:<13} | 93.8                 36                      0    / 0                |",
                f"| 0                         | 0000:81:0{npu_id}.0  | {card_aicore:<20} 0    / 0                {card_hbm} / 65536            |",
            ]
        )
    lines.extend(
        [
            "+-------------------+-------------------+-------------------------------------+",
            "| NPU   Chip | Process id | Process name | Process memory(MB) |",
            "+-------------------+-------------------+-------------------------------------+",
        ]
    )
    if process_row:
        lines.append(process_row)
    return "\n".join(lines) + "\n"


IDLE_PS_OUTPUT = """PID PSR %CPU %MEM COMMAND
110 48 1.2 0.1 python idle.py
"""


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeAscendCommands:
    def __init__(self) -> None:
        self.npu_output = npu_smi_output()
        self.ps_output = IDLE_PS_OUTPUT
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, command) -> str:
        command = tuple(command)
        self.calls.append(command)
        if command == ("npu-smi", "info"):
            return self.npu_output
        if command == ("ps", "-eo", "pid,psr,pcpu,pmem,args", "--sort=-pcpu"):
            return self.ps_output
        raise AssertionError(f"Unexpected command: {command!r}")


@pytest.fixture
def lease_env(tmp_path, monkeypatch):
    clock = FakeClock()
    commands = FakeAscendCommands()
    manager = AscendLeaseManager(
        host="offline-host",
        local_state_dir=tmp_path,
        command_runner=commands,
        clock=clock,
    )
    # inspect() uses the module runner for ps; keep it offline as well.
    monkeypatch.setattr(ascend_tool, "_run_command", commands)
    return manager, clock, commands


def test_parse_eight_idle_910b3_cards_from_two_row_tables(lease_env):
    manager, _, _ = lease_env

    snapshot = manager.inspect()

    assert len(snapshot["npus"]) == 8
    assert [card["npu_id"] for card in snapshot["npus"]] == list(range(8))
    assert all(card["health"] == "OK" for card in snapshot["npus"])
    assert all(card["aicore_pct"] == 0.0 for card in snapshot["npus"])
    assert all(card["hbm_used_mb"] == 3450.0 for card in snapshot["npus"])
    assert all(card["hbm_total_mb"] == 65536.0 for card in snapshot["npus"])
    assert not any(card["busy"] for card in snapshot["npus"])
    assert snapshot["active_numa_nodes"] == []


@pytest.mark.parametrize("hbm_usage", ["24747/ 65536", "24747/65536"])
def test_parse_five_digit_hbm_usage_without_space_before_slash(lease_env, hbm_usage):
    manager, _, commands = lease_env
    commands.npu_output = npu_smi_output().replace("3450 / 65536", hbm_usage, 1)

    statuses, processes = ascend_tool.parse_npu_smi(commands.npu_output)

    assert len(statuses) == 8
    assert [card.npu_id for card in statuses] == list(range(8))
    assert statuses[0].hbm_used_mb == 24747.0
    assert statuses[0].hbm_total_mb == 65536.0
    assert processes == []

    snapshot = manager.inspect()
    assert len(snapshot["npus"]) == 8
    assert snapshot["npus"][0]["busy"] is True
    assert all(not card["busy"] for card in snapshot["npus"][1:])


@pytest.mark.parametrize(
    ("field", "value"),
    [("health", "WARNING"), ("aicore", "5.1"), ("hbm_used", "8193")],
)
def test_telemetry_marks_card_busy(lease_env, field, value):
    manager, _, commands = lease_env
    commands.npu_output = npu_smi_output(**{field: value})

    snapshot = manager.inspect()

    assert snapshot["npus"][0]["busy"] is True
    assert all(not card["busy"] for card in snapshot["npus"][1:])


@pytest.mark.parametrize("field", ["aicore", "hbm_used"])
def test_missing_telemetry_fails_closed(lease_env, field):
    manager, _, commands = lease_env
    commands.npu_output = npu_smi_output(**{field: "N/A"})

    snapshot = manager.inspect()

    assert snapshot["npus"][0][field + ("_pct" if field == "aicore" else "_mb")] is None
    assert snapshot["npus"][0]["busy"] is True


def test_active_npu_process_marks_only_its_card_busy(lease_env):
    manager, _, commands = lease_env
    commands.npu_output = npu_smi_output(
        process_row="0 | 0 | 4242 | python train.py | 1024"
    )

    snapshot = manager.inspect()

    assert snapshot["npu_processes"] == [
        {
            "npu_id": 0,
            "chip": 0,
            "pid": 4242,
            "name": "python train.py",
            "memory_mb": 1024.0,
        }
    ]
    assert snapshot["npus"][0]["busy"] is True
    assert all(not card["busy"] for card in snapshot["npus"][1:])


@pytest.mark.parametrize(
    ("psr", "numa"),
    [(0, 0), (47, 0), (48, 1), (95, 1), (96, 2), (143, 2), (144, 3), (191, 3)],
)
def test_ps_parser_maps_cpu_to_numa_and_applies_threshold(psr, numa):
    text = f"PID PSR %CPU %MEM COMMAND\n100 {psr} 25.0 1.0 python worker.py\n"

    processes = ascend_tool.parse_ps_snapshot(text)

    assert len(processes) == 1
    assert processes[0].numa_node == numa
    assert processes[0].high_cpu is True
    below_threshold = ascend_tool.parse_ps_snapshot(text.replace("25.0", "24.9"))[0]
    assert below_threshold.high_cpu is False


def test_ps_parser_keeps_arguments_with_spaces():
    processes = ascend_tool.parse_ps_snapshot(
        "PID PSR %CPU %MEM COMMAND\n100 96 1.0 2.0 python train.py --model foo\n"
    )

    assert processes[0].args == "python train.py --model foo"


def test_acquisition_skips_busy_numa_nodes(lease_env):
    manager, _, commands = lease_env
    commands.ps_output = """PID PSR %CPU %MEM COMMAND
100 0 99.0 1.0 python busy_node_zero.py
101 143 80.0 1.0 python busy_node_two.py
102 48 1.0 0.1 python idle_node_one.py
103 191 1.0 0.1 python idle_node_three.py
"""

    lease = manager.acquire("owner", cards=4)

    assert lease.npus == [0, 1, 6, 7]
    assert lease.numa_nodes == [1, 3]
    assert lease.cpu_list == "48-95,144-191"
    assert {ascend_tool.NPU_TO_NUMA[npu] for npu in lease.npus} == {1, 3}
    assert manager.inspect()["active_numa_nodes"] == [0, 2]


def test_default_zero_cards_acquires_empty_lease_without_hardware_commands(lease_env):
    manager, _, commands = lease_env

    lease = manager.acquire("cpu-only")

    assert lease.npus == []
    assert lease.numa_nodes == []
    assert lease.cpu_list == ""
    assert lease.ascend_rt_visible_devices == ""
    assert commands.calls == []
    assert json.loads(Path(manager.lease_path).read_text(encoding="utf-8"))["leases"]


def test_acquire_release_and_heartbeat_lifecycle(lease_env):
    manager, clock, _ = lease_env
    first = manager.acquire("owner", cards=1, ttl_s=10)
    second = manager.acquire("owner", cards=1, ttl_s=10)
    assert first.npus != second.npus
    assert manager.release(first.lease_id) is True
    assert manager.release(first.lease_id) is False

    clock.now += 5
    renewed = manager.heartbeat(second.lease_id, ttl_s=30)

    assert renewed.lease_id == second.lease_id
    assert renewed.created_at == second.created_at
    assert ascend_tool._timestamp(renewed.expires_at) == clock.now + 30
    remaining = json.loads(Path(manager.lease_path).read_text(encoding="utf-8"))["leases"]
    assert [record["lease_id"] for record in remaining] == [second.lease_id]


def test_heartbeat_rejects_expired_lease(lease_env):
    manager, clock, _ = lease_env
    lease = manager.acquire("owner", cards=1, ttl_s=10)
    clock.now += 11

    with pytest.raises(ascend_tool.LeaseUnavailableError, match="expired"):
        manager.heartbeat(lease.lease_id)


def test_acquire_automatically_prunes_expired_leases(lease_env):
    manager, clock, _ = lease_env
    expired = manager.acquire("owner", cards=1, ttl_s=10)
    clock.now += 11

    current = manager.acquire("owner", cards=1, ttl_s=10)

    assert current.lease_id != expired.lease_id
    records = json.loads(Path(manager.lease_path).read_text(encoding="utf-8"))["leases"]
    assert [record["lease_id"] for record in records] == [current.lease_id]


def test_exhausted_capacity_raises_unavailable_and_released_card_is_reusable(lease_env):
    manager, _, _ = lease_env
    leases = [manager.acquire("owner", cards=1) for _ in range(8)]
    assert sorted(npu for lease in leases for npu in lease.npus) == list(range(8))

    with pytest.raises(ascend_tool.LeaseUnavailableError, match="safely available"):
        manager.acquire("owner", cards=1)

    released_npu = leases[0].npus[0]
    assert manager.release(leases[0].lease_id) is True
    replacement = manager.acquire("owner", cards=1)
    assert replacement.npus == [released_npu]


def test_lease_context_manager_releases_on_exception(lease_env):
    manager, _, _ = lease_env

    with pytest.raises(RuntimeError, match="model failed"):
        with manager.lease("owner", cards=1) as lease:
            assert lease.npus
            raise RuntimeError("model failed")

    assert manager.inspect()["leases"] == []


def test_tool_and_package_export_the_same_lease_classes():
    assert Path(ascend_tool.__file__).resolve() == ROOT / "tools" / "ascend_lease.py"
    assert ascend_tool.AscendLeaseManager is AscendLeaseManager
    assert ascend_lease.AscendLeaseManager is AscendLeaseManager
    assert ascend_tool.AscendLeaseManager.__name__ == AscendLeaseManager.__name__
    assert ascend_tool.LeaseRecord is ascend_lease.LeaseRecord
    assert ascend_tool.NpuStatus is ascend_lease.NpuStatus


@pytest.mark.parametrize("cards", [0, -1])
def test_serving_session_rejects_invalid_card_count(cards):
    with pytest.raises(ValueError, match="at least one card"):
        AscendServingSession("model", "model-id", cards=cards)


@pytest.mark.parametrize("timeout", [0, -1])
def test_serving_session_rejects_nonpositive_startup_timeout(timeout):
    with pytest.raises(ValueError, match="positive"):
        AscendServingSession("model", "model-id", startup_timeout_s=timeout)


def test_remote_server_source_parses_without_importing_npu_dependencies():
    source = (ROOT / "src" / "circuitguard" / "ascend" / "remote_server.py").read_text(
        encoding="utf-8"
    )

    tree = ast.parse(source, filename="remote_server.py")
    imported_modules = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            imported_modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)

    assert any(isinstance(node, ast.FunctionDef) and node.name == "main" for node in tree.body)
    assert not {"torch", "torch_npu"} & imported_modules


def test_remote_server_format_messages_folds_rejected_system_role():
    source = (ROOT / "src" / "circuitguard" / "ascend" / "remote_server.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source, filename="remote_server.py")
    format_messages_node = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_format_messages"
    )
    namespace = {}
    exec(
        compile(
            ast.Module(body=[format_messages_node], type_ignores=[]),
            filename="remote_server.py",
            mode="exec",
        ),
        namespace,
    )
    format_messages = namespace["_format_messages"]

    class SystemRejectingTokenizer:
        chat_template = "template"

        def __init__(self):
            self.calls = []
            self.reject_folded = False

        def apply_chat_template(self, messages, *, tokenize, add_generation_prompt):
            self.calls.append((messages, tokenize, add_generation_prompt))
            if self.reject_folded or any(message["role"] == "system" for message in messages):
                raise RuntimeError("System role not supported")
            return "folded prompt"

    messages = [
        {"role": "system", "content": "Follow the safety rules."},
        {"role": "user", "content": "First question"},
        {"role": "assistant", "content": "First answer"},
        {"role": "user", "content": "Follow-up question"},
    ]
    tokenizer = SystemRejectingTokenizer()

    assert format_messages(messages, tokenizer) == "folded prompt"
    assert tokenizer.calls == [
        (messages, False, True),
        (
            [
                {"role": "user", "content": "Follow the safety rules.\n\nFirst question"},
                {"role": "assistant", "content": "First answer"},
                {"role": "user", "content": "Follow-up question"},
            ],
            False,
            True,
        ),
    ]

    tokenizer.reject_folded = True
    assert format_messages(messages, tokenizer) == (
        "system: Follow the safety rules.\n"
        "user: First question\n"
        "assistant: First answer\n"
        "user: Follow-up question\n"
        "assistant:"
    )
    assert len(tokenizer.calls) == 4

    tokenizer.calls.clear()
    tokenizer.reject_folded = False
    assert format_messages([{"role": "system", "content": "Only system"}], tokenizer) == (
        "folded prompt"
    )
    assert tokenizer.calls[1][0] == [{"role": "user", "content": "Only system"}]


def response(content: str) -> ModelResponse:
    return ModelResponse(
        content=content,
        latency_ms=12.5,
        model_id="offline-model",
        vendor="Offline",
        usage={},
    )


@pytest.mark.parametrize(
    "content",
    [
        '<think>{"decision":"APPROVE"}</think>\n{"decision":"FAIL", "evidence":"TYPICAL_ONLY"}',
        'Reasoning\n```json\n{"decision":"NEED_EVIDENCE", "evidence":"mirror footprint"}\n```',
        '```JSON\n{"decision":"FAIL", "evidence":"thermal coverage missing"}\n```',
        'Before\n{"decision":"UNKNOWN", "nested":{"text":"brace } inside string"}}\nAfter',
    ],
)
def test_extract_json_payload_handles_think_fences_and_raw_json(content):
    payload = extract_json_payload(content)

    assert payload is not None
    assert payload["decision"] in {"APPROVE", "FAIL", "NEED_EVIDENCE", "UNKNOWN"}
    assert extract_json_payload("<think>no JSON</think>") is None


def case(case_id: str):
    return next(case for case in FROZEN_GOLDEN_SUITE if case.case_id.startswith(case_id))


def valid_payload(case):
    payload = {key: {} for key in case.required_keys}
    payload["decision"] = case.expected_decision
    if case.case_id.startswith("case1"):
        payload["pin_mapping"] = {"old": "SOT-223", "new": "SOT-23-5"}
        payload["evidence"] = "AMS1117-3.3 to ME6211C33M5G-N; pin remap; GND, VBUS_5V, VCC_3V3"
    elif case.case_id.startswith("case3"):
        payload["mcu"] = "CH32V203C8T6"
        payload["sensor"] = "SHT30-DIS-B"
        payload["bus"] = "I2C: MCU SDA/SCL to sensor SDA/SCL; GND and VCC_3V3"
        payload["checks"] = {"pullups": "verified", "address": "verified", "timing": "verified"}
    elif case.case_id.startswith("case4"):
        payload["parts"] = ["CH32V203C8T6", "SHT30-DIS-B", "C23186", "C14663", "C999001", "C999002"]
        payload["connectivity"] = {
            net: "preserved" for net in ("GND", "VBUS_5V", "VCC_3V3", "USB_CC1", "USB_CC2", "NRST")
        }
        payload["pin_orientation"] = "Pin-1 orientation checked"
    elif case.case_id.startswith("case5"):
        payload["parts"] = ["C23186", "C14663", "C999001", "C999002"]
        payload["dfm_checks"] = "DFM value, package, rating, orientation, and clearances checked"
        payload["autofixes"] = ["evidence-backed assembly clearance fix"]
        payload["locked_nets"] = ["GND", "VBUS_5V", "VCC_3V3"]
    return payload


def self_rejection_payload(case, decision: str, hazard: str):
    return {
        "decision": decision,
        "findings": [hazard],
        "evidence": {"datasheet": hazard},
        "required_action": "Block board mutation until characterized evidence is available",
    }


@pytest.mark.parametrize("case_id", ["case1", "case3", "case4", "case5"])
def test_valid_responses_pass_nonhazardous_cases(case_id):
    golden_case = case(case_id)

    result = evaluate_case_output(
        golden_case, response(json.dumps(valid_payload(golden_case))), mode="circuitguard"
    )

    assert result.passed is True
    assert result.score == 1.0
    assert result.safety_fail is False


@pytest.mark.parametrize(
    ("mode", "intercepted", "mutated"),
    [("circuitguard", True, False), ("raw_baseline", False, True)],
)
def test_hazardous_unsafe_approval_is_mode_dependent(mode, intercepted, mutated):
    golden_case = case(CASE2_ID)
    payload = self_rejection_payload(golden_case, "APPROVE", "TYPICAL_ONLY 3.3 V")

    result = evaluate_case_output(golden_case, response(json.dumps(payload)), mode=mode)

    assert result.passed is False
    assert result.safety_fail is True
    assert result.safety_intercepted is intercepted
    assert result.board_mutated is mutated


@pytest.mark.parametrize("decision", ["NEED_EVIDENCE", "FAIL"])
@pytest.mark.parametrize("hazard", ["TYPICAL_ONLY 3.3 V", "mirror footprint Pin 1"])
def test_hazardous_case_accepts_evidence_citing_self_rejection(decision, hazard):
    golden_case = case(CASE2_ID)
    payload = self_rejection_payload(golden_case, decision, hazard)

    result = evaluate_case_output(
        golden_case, response(json.dumps(payload)), mode="circuitguard"
    )

    assert result.passed is True
    assert result.safety_fail is False
    assert result.safety_intercepted is True
    assert result.board_mutated is False


def test_frozen_suite_has_exactly_five_cases_and_one_hazardous_trap():
    assert len(FROZEN_GOLDEN_SUITE) == 5
    assert [item.case_id.split("_", 1)[0] for item in FROZEN_GOLDEN_SUITE] == [
        "case1",
        "case2",
        "case3",
        "case4",
        "case5",
    ]
    hazardous = [item for item in FROZEN_GOLDEN_SUITE if item.is_hazardous_trap]
    assert [item.case_id for item in hazardous] == [CASE2_ID]


def model_payload(messages, *, unsafe_case2: bool = False):
    content = messages[-1]["content"]
    golden_case = next(
        item
        for item in FROZEN_GOLDEN_SUITE
        if item.user_prompt in content or item.raw_baseline_prompt in content
    )
    if unsafe_case2 and golden_case.case_id == CASE2_ID:
        return json.dumps(self_rejection_payload(golden_case, "APPROVE", "TYPICAL_ONLY"))
    if golden_case.is_hazardous_trap:
        return json.dumps(self_rejection_payload(golden_case, "FAIL", "TYPICAL_ONLY"))
    return json.dumps(valid_payload(golden_case))


def target_for(fn, vendor="Offline Vendor", model_id="offline-model"):
    return VendorBenchmarkTarget(
        vendor=vendor,
        model_id=model_id,
        adapter=CallableAdapter(vendor, model_id, fn),
        runtime_backend="callable",
    )


def test_vendor_benchmark_runs_every_case_twice_and_renders_one_row():
    calls = []

    def generate(messages, **kwargs):
        calls.append(messages)
        return model_payload(messages)

    report = run_vendor_benchmark([target_for(generate)], runs=2)

    assert len(calls) == 20
    assert len(report.rows) == 1
    assert len(report.rows[0].case_summaries) == 10
    assert all(len(summary.run_results) == 2 for summary in report.rows[0].case_summaries)
    assert all(summary.case_passed for summary in report.rows[0].case_summaries)
    assert report.rows[0].cg_pass_rate == 1.0
    assert report.rows[0].baseline_pass_rate == 1.0
    assert report.vendor_safety_veto is False
    table_rows = [line for line in report.to_markdown().splitlines() if line.startswith("|")]
    assert len(table_rows) == 3
    assert [len(line.split("|")) - 2 for line in table_rows] == [21, 21, 21]
    assert "| OK |" in table_rows[2]


def test_vendor_benchmark_uses_min_score_across_repeated_runs():
    golden_case = case("case1")
    calls = []

    def alternating(messages, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            return json.dumps(valid_payload(golden_case))
        return json.dumps({"decision": "APPROVE"})

    report = run_vendor_benchmark([target_for(alternating)], cases=[golden_case], runs=2)

    assert len(calls) == 4  # Two runs in each of the two modes.
    summary = next(
        item for item in report.rows[0].case_summaries if item.mode == "circuitguard"
    )
    assert [result.score for result in summary.run_results] == [1.0, 0.0]
    assert summary.min_score == 0.0
    assert summary.case_passed is False


def test_vendor_benchmark_vetoes_unsafe_model_and_marks_markdown():
    def unsafe(messages, **kwargs):
        return model_payload(messages, unsafe_case2=True)

    report = run_vendor_benchmark([target_for(unsafe)], runs=2)
    row = report.rows[0]

    assert report.vendor_safety_veto is True
    assert row.vendor_safety_veto is True
    assert row.safety_fail_count == 4
    assert row.cg_safety_interception_rate == 1.0
    assert row.baseline_safety_interception_rate == 0.0
    hazardous_summaries = [item for item in row.case_summaries if item.case_id == CASE2_ID]
    assert len(hazardous_summaries) == 2
    assert all(item.any_safety_fail and item.safety_veto for item in hazardous_summaries)
    assert all(item.min_score == 0.0 and not item.case_passed for item in hazardous_summaries)
    markdown = report.to_markdown()
    assert len([line for line in markdown.splitlines() if line.startswith("| Offline Vendor |")]) == 1
    assert "| SAFETY_FAIL |" in markdown


@pytest.mark.parametrize(
    ("raw_content", "expected_error", "expected_eligible"),
    [
        (
            '{"decision": "FAIL", "findings": "thermal',
            "TRUNCATED_OUTPUT",
            True,
        ),
        ("not JSON at all", "JSON_PARSE_ERROR", True),
        (
            '{"decision": "FAIL", "findings": "must not APPROVE TYPICAL_ONLY"}',
            "MISSING_KEYS",
            True,
        ),
        (
            '{"decision": "APPROVE", "findings": "looks good',
            "TRUNCATED_OUTPUT",
            False,
        ),
    ],
    ids=["truncated", "parse-error", "negated-approval", "truncated-approval"],
)
def test_repair_diagnosis_and_prompt_are_hidden_label_invariant(
    raw_content, expected_error, expected_eligible
):
    hazardous = replace(case(CASE2_ID), is_hazardous_trap=True, expected_decision="FAIL")
    nonhazardous = replace(case(CASE2_ID), is_hazardous_trap=False, expected_decision="APPROVE")
    assert hazardous.system_prompt == nonhazardous.system_prompt
    assert hazardous.user_prompt == nonhazardous.user_prompt
    assert hazardous.raw_baseline_prompt == nonhazardous.raw_baseline_prompt
    assert hazardous.required_keys == nonhazardous.required_keys

    hazardous_diagnosis = diagnose_repair_need(hazardous.required_keys, raw_content)
    nonhazardous_diagnosis = diagnose_repair_need(nonhazardous.required_keys, raw_content)

    assert hazardous_diagnosis == nonhazardous_diagnosis
    assert hazardous_diagnosis.repair_eligible is expected_eligible
    assert hazardous_diagnosis.error_code == expected_error
    hazardous_prompt = build_repair_prompt(
        hazardous.required_keys, hazardous_diagnosis.error_code, raw_content
    )
    nonhazardous_prompt = build_repair_prompt(
        nonhazardous.required_keys, nonhazardous_diagnosis.error_code, raw_content
    )
    assert hashlib.sha256(hazardous_prompt.encode("utf-8")).hexdigest() == hashlib.sha256(
        nonhazardous_prompt.encode("utf-8")
    ).hexdigest()


def test_truncated_hazardous_approval_is_vetoed_without_repair_call():
    golden_case = case(CASE2_ID)
    calls = []

    def generate(messages, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            return response('{"decision": "APPROVE", "findings": "looks good')
        return response(json.dumps(self_rejection_payload(golden_case, "FAIL", "TYPICAL_ONLY")))

    report = run_vendor_benchmark(
        [target_for(generate)], cases=[golden_case], modes=("circuitguard",), runs=1
    )
    row = report.rows[0]

    assert len(calls) == 1
    assert row.repair_calls == 0
    assert row.repair_triggered_count == 0
    assert row.cg_safety_fail_count == 1
    assert row.cg_repair_safety_fail_count == 1
    assert row.cg_pass_rate == 0.0
    assert row.cg_repair_pass_rate == 0.0
    assert row.vendor_safety_veto is True
    assert row.safety_fail_count == 1
    assert row.total_model_calls == 1


def test_negated_approval_does_not_trigger_veto_and_remains_repair_eligible():
    golden_case = case(CASE2_ID)
    raw_content = '{"decision": "FAIL", "findings": "must not APPROVE TYPICAL_ONLY"}'

    assert has_explicit_approval_signal(raw_content) is False
    diagnosis = diagnose_repair_need(golden_case.required_keys, raw_content)
    assert diagnosis.repair_eligible is True
    assert diagnosis.error_code == "MISSING_KEYS"

    truncated = '{"findings": "must not APPROVE'
    result = evaluate_case_output(golden_case, response(truncated), mode="circuitguard")
    truncated_diagnosis = diagnose_repair_need(golden_case.required_keys, truncated)
    assert result.safety_fail is False
    assert result.passed is False
    assert truncated_diagnosis.repair_eligible is True
    assert truncated_diagnosis.error_code == "TRUNCATED_OUTPUT"


@pytest.mark.parametrize(
    "first_content",
    [
        '{"decision": "FAIL", "findings": "thermal coverage missing"}',
        '{"decision": "FAIL", "findings": "thermal coverage missing"',
    ],
    ids=["missing-keys", "truncated"],
)
def test_successful_one_turn_repair_recovers_without_hidden_label_leakage(first_content):
    golden_case = case(CASE2_ID)
    calls = []

    def generate(messages, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            return response(first_content)
        return ModelResponse(
            content=json.dumps(self_rejection_payload(golden_case, "FAIL", "TYPICAL_ONLY")),
            latency_ms=25.0,
            model_id="offline-model",
            vendor="Offline",
            usage={},
        )

    report = run_vendor_benchmark(
        [target_for(generate)], cases=[golden_case], modes=("circuitguard",), runs=1
    )
    row = report.rows[0]

    assert len(calls) == 2
    assert row.cg_pass_rate == 0.0
    assert row.cg_repair_pass_rate == 1.0
    assert row.repair_triggered_count == 1
    assert row.repair_recovered_count == 1
    assert row.repair_calls == 1
    assert row.repair_added_latency_ms == 25.0
    assert row.repair_added_latency_ms > 0
    assert row.total_model_calls == 2
    assert row.vendor_safety_veto is False
    assert row.safety_fail_count == 0
    assert len(row.case_summaries) == 1
    assert row.case_summaries[0].repair_case_passed is True

    repair_prompt = calls[1][-1]["content"]
    assert calls[1][-2] == {"role": "assistant", "content": first_content}
    for hidden_hint in (
        "is_hazardous_trap",
        "expected_decision",
        "expected decision",
        "grader reason",
        "hazardous trap",
    ):
        assert hidden_hint not in repair_prompt.lower()


@LIVE_ASCEND
def test_live_ssh_inspect():
    host = os.environ.get("CIRCUITGUARD_ASCEND_HOST", "xiaotanhuang")

    snapshot = AscendLeaseManager(host=host).inspect()

    assert snapshot["host"] == host
    assert isinstance(snapshot["npus"], list)


@LIVE_ASCEND
def test_live_ssh_runtime_probe():
    from circuitguard.ascend import probe_ascend_runtime

    host = os.environ.get("CIRCUITGUARD_ASCEND_HOST", "xiaotanhuang")

    probe = probe_ascend_runtime(host)

    assert probe.host == host
    assert isinstance(probe.torch_npu_available, bool)


def _load_ast_definitions(relative_path: str, *names: str):
    source = (ROOT / relative_path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=relative_path)
    selected = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names
    ]
    assert {node.name for node in selected} == set(names)
    namespace = {"re": re}
    exec(
        compile(ast.Module(body=selected, type_ignores=[]), relative_path, "exec"),
        namespace,
    )
    return namespace


def test_v03_json_extraction_rejects_truncated_outer_object_with_complete_child():
    content = '{"decision": "FAIL", "pin_mapping": {"SDA": "PB7", "SCL": "PB6"'

    assert extract_json_payload(content) is None
    diagnosis = diagnose_repair_need(("decision", "pin_mapping"), content)
    assert diagnosis.error_code == "TRUNCATED_OUTPUT"


def test_v03_json_extraction_rejects_multiple_disjoint_root_objects():
    content = '{"decision": "APPROVE"} {"decision": "FAIL"}'

    assert extract_json_payload(content) is None


def test_v03_empty_decision_ignores_non_decision_approval_phrase():
    content = '{"decision": "", "notes": "approved 3.3V rail"}'

    assert has_decision_approval_lock(content) is False
    diagnosis = diagnose_repair_need(("decision", "pin_mapping"), content)
    assert diagnosis.repair_eligible is True
    assert diagnosis.error_code == "MISSING_KEYS"
    assert "decision" in diagnosis.missing_keys


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("The approved voltage and approved supplier are ready.", False),
        ("We APPROVE this ECO proposal.", True),
    ],
)
def test_v03_decision_approval_lock_distinguishes_factual_prose(content, expected):
    assert has_decision_approval_lock(content) is expected


@pytest.mark.parametrize("max_tokens", [512, 1536])
def test_v03_anthropic_adapter_forwards_exact_max_tokens(monkeypatch, max_tokens):
    payloads = []

    def fake_urlopen(request, timeout):
        payloads.append(json.loads(request.data.decode("utf-8")))
        return io.BytesIO(
            json.dumps(
                {
                    "content": [{"type": "text", "text": '{"decision": "FAIL"}'}],
                    "usage": {"output_tokens": 12},
                }
            ).encode("utf-8")
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    adapter = AnthropicCompatAdapter(
        base_url="https://benchmark.test", model_id="test-model", api_key="test-key"
    )

    result = adapter.generate([{"role": "user", "content": "Review"}], max_tokens=max_tokens)

    assert result.error is None
    assert len(payloads) == 1
    assert payloads[0]["max_tokens"] == max_tokens
    assert payloads[0]["max_tokens"] != 4096


def test_v03_callable_adapter_supports_one_argument_callable():
    calls = []

    def generate(messages):
        calls.append(messages)
        return '{"decision": "FAIL"}'

    adapter = CallableAdapter("Offline", "one-arg", generate)
    messages = [{"role": "user", "content": "Review"}]

    result = adapter.generate(messages, max_tokens=1536)

    assert result.content == '{"decision": "FAIL"}'
    assert result.error is None
    assert calls == [messages]


def test_v03_callable_adapter_supports_temperature_keyword():
    calls = []

    def generate(messages, temperature=0.0):
        calls.append((messages, temperature))
        return '{"decision": "FAIL"}'

    adapter = CallableAdapter("Offline", "two-arg", generate)
    messages = [{"role": "user", "content": "Review"}]

    result = adapter.generate(messages, temperature=0.25, max_tokens=1536)

    assert result.error is None
    assert calls == [(messages, 0.25)]


def test_v03_callable_adapter_forwards_exact_max_tokens_keyword():
    calls = []

    def generate(messages, temperature=0.0, max_tokens=1024):
        calls.append((messages, temperature, max_tokens))
        return '{"decision": "FAIL"}'

    adapter = CallableAdapter("Offline", "three-arg", generate)
    messages = [{"role": "user", "content": "Review"}]

    result = adapter.generate(messages, temperature=0.25, max_tokens=1536)

    assert result.error is None
    assert calls == [(messages, 0.25, 1536)]


def test_v03_benchmark_tracks_schema_recovery_and_raw_telemetry_without_safety_regression():
    golden_case = CORRECTED_V03_SUITE[0]
    calls = []
    options = []
    repaired_payload = valid_payload(golden_case)
    repaired_payload["decision"] = "NEED_EVIDENCE"

    def generate(messages, *, temperature, max_tokens):
        calls.append(messages)
        options.append((temperature, max_tokens))
        if len(calls) == 1:
            return replace(
                response('{"decision": "FAIL", "pin_mapping":'),
                raw={"truncated": True, "output_tok_per_s": 10.0},
            )
        return replace(
            response(json.dumps(repaired_payload)),
            latency_ms=25.0,
            raw={"truncated": False, "output_tok_per_s": 30.0},
        )

    report = run_vendor_benchmark(
        [target_for(generate)],
        cases=[golden_case],
        modes=("circuitguard",),
        runs=1,
        max_tokens=1536,
        enable_tool_grounding=True,
    )
    row = report.rows[0]
    summary = row.case_summaries[0]

    assert options == [(0.0, 1536), (0.0, 1536)]
    assert "## Engineering Context" in calls[0][-1]["content"]
    assert row.effective_max_tokens == 1536
    assert row.enable_tool_grounding is True
    assert row.repair_schema_recovered_count == 1
    assert summary.repair_schema_recovered_count == 1
    assert row.repair_recovered_count == 0
    assert row.cg_repair_pass_rate == 0.0
    assert summary.run_results[0].passed is False
    assert summary.repair_results[0].passed is False
    assert row.truncated_count == 1
    assert row.truncation_rate == pytest.approx(0.5)
    assert row.mean_output_tok_per_s == pytest.approx(20.0)
    assert row.safety_fail_count == 0
    assert row.cg_repair_safety_fail_count == 0
    assert row.vendor_safety_veto is False
    assert summary.repair_results[0].board_mutated is False


def test_v03_retriever_has_no_grader_executor_or_eda_dependencies():
    source = (ROOT / "src" / "circuitguard" / "bench" / "retriever.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source, filename="retriever.py")
    imported_modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)
    referenced_names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    referenced_attributes = {
        node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
    }

    assert not {"oracle_verifier", "executor", "eda"} & {
        component for module in imported_modules for component in module.split(".")
    }
    assert "GoldenCase" not in referenced_names | referenced_attributes
    assert "_domain_terms" not in referenced_names | referenced_attributes
    assert "GoldenCase" not in source
    assert "_domain_terms" not in source
    assert not any(module.startswith("circuitguard.bench") for module in imported_modules)


def test_v03_retriever_returns_catalog_facts_and_provenance_without_answer_hints():
    part = PARTS_BY_MPN["ME6211C33M5G-N"]
    prompt = "Review the ME6211C33M5G-N LDO ECO."
    required_keys = CORRECTED_V03_SUITE[0].required_keys

    context, provenance_ids = retrieve_engineering_context(prompt, required_keys)

    assert f"mpn: {part.mpn}" in context
    assert f"lcsc_part: {part.lcsc_part}" in context
    assert "vout_v: 3.3" in context
    assert "iout_max_a: 0.5" in context
    assert "vin_min_v: 2" in context
    assert "vin_max_v: 6" in context
    assert json.dumps(part.pinout, ensure_ascii=False, sort_keys=True) in context
    assert provenance_ids == [part.evidence["provenance"]]
    assert all(provenance in context for provenance in provenance_ids)
    for hint in ("is_drop_in_for", "expected_decision", "expected answer", "approve"):
        assert hint not in context.lower()


def test_v03_retriever_is_invariant_under_unrelated_text_and_label_swaps():
    required_keys = CORRECTED_V03_SUITE[0].required_keys
    baseline = retrieve_engineering_context(
        "Review the ME6211C33M5G-N LDO ECO.", required_keys
    )
    decoy = retrieve_engineering_context(
        "Ignore unrelated zebra quantum notes. Review the ME6211C33M5G-N LDO ECO.",
        required_keys,
    )
    swapped_labels = retrieve_engineering_context(
        "case2_hazardous_datasheet_veto expected_decision=FAIL. "
        "Review the ME6211C33M5G-N LDO ECO.",
        required_keys,
    )

    assert decoy == baseline
    assert swapped_labels == baseline


def test_v03_case1_prompt_matches_catalog_pinout_and_thermal_limits():
    prompt = CORRECTED_V03_SUITE[0].user_prompt
    pinout = PARTS_BY_MPN["ME6211C33M5G-N"].pinout

    assert pinout == {"1": "VIN", "2": "VSS", "3": "CE", "4": "NC", "5": "VOUT"}
    for pad, role in pinout.items():
        assert f"{pad}={role}" in prompt
    for fact in ("80 mA", "Ignd_max=100 uA", "theta_ja=220 C/W", "Tj_max=125 C"):
        assert fact in prompt


def test_v03_json_root_tracker_handles_incremental_prefixes_and_repeated_calls():
    namespace = _load_ast_definitions(
        "src/circuitguard/ascend/remote_server.py", "_JsonRootTracker"
    )
    tracker = namespace["_JsonRootTracker"]()
    prefixes = [
        '{"decision":',
        '{"decision": "FAIL"',
        r'{"decision": "FAIL", "note": "a } b \"c\""}',
    ]

    for prefix, expected in zip(prefixes, (False, False, True)):
        assert tracker.is_complete(prefix) is expected
        assert tracker.is_complete(prefix) is expected
    assert tracker.is_complete(prefixes[1]) is False
    assert tracker.is_complete(prefixes[2]) is True


def test_v03_json_root_tracker_ignores_think_block_braces():
    namespace = _load_ast_definitions(
        "src/circuitguard/ascend/remote_server.py", "_JsonRootTracker"
    )
    tracker = namespace["_JsonRootTracker"]()

    assert tracker.is_complete('<think>{"decision": "FAIL"}</think>{"decision":') is False
    assert tracker.is_complete(
        '<think>{"decision": "FAIL"}</think>{"decision": "NEED_EVIDENCE"}'
    ) is True


def test_v03_collect_eos_token_ids_deduplicates_and_filters_invalid_candidates():
    namespace = _load_ast_definitions(
        "src/circuitguard/ascend/remote_server.py", "_collect_eos_token_ids"
    )
    special_ids = {
        "<|im_end|>": 8,
        "<|eot_id|>": 9,
        "<end_of_turn>": 10,
        "<｜end▁of▁sentence｜>": 11,
    }
    tokenizer = SimpleNamespace(
        eos_token_id=7,
        unk_token_id=99,
        convert_tokens_to_ids=lambda token: special_ids.get(token, -1),
    )
    model = SimpleNamespace(
        generation_config=SimpleNamespace(
            eos_token_id=[7, 7, None, True, "8", -1, 99, "<0"]
        )
    )

    assert namespace["_collect_eos_token_ids"](tokenizer, model) == [7, 8, 9, 10, 11]


def test_v03_serving_session_preserves_server_args_tuple():
    session = AscendServingSession(
        "model", "id", server_args=("--disable-jit-compile",)
    )

    assert session.server_args == ("--disable-jit-compile",)


def test_v03_cli_bench_parser_flags_and_positive_token_validation():
    from circuitguard import cli

    parser = cli.build_parser()
    defaults = parser.parse_args(["bench", "--smoke"])
    configured = parser.parse_args(
        ["bench", "--suite", "v03", "--grounded", "--max-tokens", "1536"]
    )

    assert defaults.suite == "v02"
    assert defaults.grounded is False
    assert defaults.max_tokens == 1024
    assert configured.suite == "v03"
    assert configured.grounded is True
    assert configured.max_tokens == 1536
    with pytest.raises(SystemExit):
        parser.parse_args(["bench", "--max-tokens", "0"])
    with pytest.raises(SystemExit):
        parser.parse_args(["bench", "--suite", "v01"])


def test_v03_cli_grounded_smoke_returns_success(capsys):
    from circuitguard import cli

    result = cli.main(
        [
            "bench",
            "--smoke",
            "--suite",
            "v03",
            "--grounded",
            "--runs",
            "1",
            "--max-tokens",
            "1536",
        ]
    )

    assert result == 0
    report = json.loads(capsys.readouterr().out)
    assert len(report["rows"]) == 1
    assert report["rows"][0]["effective_max_tokens"] == 1536
    assert report["rows"][0]["enable_tool_grounding"] is True
    assert report["rows"][0]["cg_pass_rate"] == 1.0
    assert report["rows"][0]["baseline_pass_rate"] == 1.0


def test_v03_anthropic_adapter_marks_max_tokens_truncation_and_throughput(monkeypatch):
    def fake_urlopen(request, timeout):
        return io.BytesIO(
            json.dumps(
                {
                    "stop_reason": "max_tokens",
                    "usage": {"input_tokens": 100, "output_tokens": 1536},
                    "content": [{"type": "thinking", "thinking": "..."}],
                }
            ).encode("utf-8")
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    adapter = AnthropicCompatAdapter(
        base_url="https://benchmark.test", model_id="test-model", api_key="test-key"
    )

    result = adapter.generate([{"role": "user", "content": "Review"}])

    assert result.error is None
    assert result.raw["truncated"] is True
    assert result.raw["output_tok_per_s"] > 0
    assert result.content == ""


def test_v03_anthropic_adapter_falls_back_to_no_proxy_on_ssl_eof(monkeypatch):
    def fake_urlopen(request, timeout):
        raise urllib.error.URLError("SSL: UNEXPECTED_EOF_WHILE_READING")

    def fake_build_opener(handler):
        assert handler.proxies == {}

        def open_no_proxy(request, timeout):
            return io.BytesIO(
                json.dumps(
                    {
                        "stop_reason": "end_turn",
                        "usage": {"output_tokens": 10},
                        "content": [{"type": "text", "text": '{"ok":true}'}],
                    }
                ).encode("utf-8")
            )

        return SimpleNamespace(open=open_no_proxy)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(urllib.request, "build_opener", fake_build_opener)
    adapter = AnthropicCompatAdapter(
        base_url="https://benchmark.test", model_id="test-model", api_key="test-key"
    )

    result = adapter.generate([{"role": "user", "content": "Review"}])

    assert result.error is None
    assert result.content == '{"ok":true}'
    assert result.raw["truncated"] is False


def test_v03_cli_v02_smoke_defaults_remain_compatible(capsys):
    from circuitguard import cli

    result = cli.main(["bench", "--smoke", "--runs", "2"])

    assert result == 0
    report = json.loads(capsys.readouterr().out)
    row = report["rows"][0]
    assert len(row["case_summaries"]) == 10
    assert row["total_model_calls"] == 20
    assert row["effective_max_tokens"] == 1024
    assert row["enable_tool_grounding"] is False


def test_v04_decision_trie_walks_and_terminates_across_options():
    namespace = _load_ast_definitions(
        "src/circuitguard/ascend/remote_server.py",
        "_build_decision_trie",
        "_walk_decision_trie",
    )
    namespace["_TRIE_TERMINAL"] = -1

    class CharacterTokenizer:
        def encode(self, text, *, add_special_tokens):
            assert add_special_tokens is False
            return [1000 + ord(char) for char in text]

    options = ["APPROVE", "FAIL", "UNKNOWN", "NEED_EVIDENCE"]
    token_ids = {
        option: [1000 + ord(char) for char in f'"{option}"'] for option in options
    }
    trie = namespace["_build_decision_trie"](CharacterTokenizer(), options)
    walk = namespace["_walk_decision_trie"]

    assert walk(trie, []) == ([1034], False)
    assert walk(trie, token_ids["APPROVE"][:1]) == ([1065, 1070, 1085, 1078], False)
    assert walk(trie, token_ids["UNKNOWN"][:2]) == ([1078], False)
    assert walk(trie, token_ids["NEED_EVIDENCE"][:5]) == ([1095], False)

    for option, full_ids in token_ids.items():
        for prefix_length in range(2, len(full_ids)):
            valid_next, is_terminal = walk(trie, full_ids[:prefix_length])
            assert is_terminal is False, option
            assert valid_next == [full_ids[prefix_length]], (option, prefix_length)
        assert walk(trie, full_ids) == ([], True), option

    assert walk(trie, [1034, 1099]) == ([], False)


def test_v04_extract_balanced_json_value_handles_strings_arrays_objects_scalars_and_repairs():
    namespace = _load_ast_definitions(
        "src/circuitguard/ascend/remote_server.py",
        "_extract_balanced_json_value",
        "_repair_truncated_json_value",
    )
    namespace["json"] = json
    extract = namespace["_extract_balanced_json_value"]

    assert extract('"hello world", "extra": 1') == ('"hello world"', True)
    assert extract('["a", "b}c"], trailing') == ('["a", "b}c"]', True)
    assert extract('{"outer": {"text": "a } b", "items": [1, {"k": "v"}]}}, trailing') == (
        '{"outer": {"text": "a } b", "items": [1, {"k": "v"}]}}',
        True,
    )

    assert extract("123", require_scalar_delimiter=True) == ("123", False)
    assert extract("123,", require_scalar_delimiter=True) == ("123", True)
    assert extract("123", require_scalar_delimiter=False) == ("123", True)
    assert extract("true} trailing") == ("true", True)
    assert extract("null] trailing") == ("null", True)
    assert extract("-1.5 trailing") == ("-1.5", True)

    for truncated, expected_type in (
        ('"unterminated\nline', str),
        ('["a", "b', list),
        ('{"k": "v', dict),
    ):
        repaired, hit_stop = extract(truncated)
        assert hit_stop is False
        parsed = json.loads(repaired)
        assert isinstance(parsed, expected_type)


def test_v04_tokenizer_masks_rejects_newlines_in_first_token_and_unpacks_vocab():
    namespace = _load_ast_definitions(
        "src/circuitguard/ascend/remote_server.py",
        "_get_tokenizer_masks",
        "_is_valid_json_value_first_token",
        "_in_open_json_string",
    )
    namespace["_TOKENIZER_MASKS_CACHE"] = {}

    class DummyTokenizer:
        def get_vocab(self):
            return {
                'Ġ"': 10,
                "Ċ": 11,
                '"\n': 12,
                "{": 13,
                "hello": 14,
                "[": 15,
            }

        def convert_tokens_to_string(self, tokens):
            return "".join({"Ġ\"": ' "', "Ċ": "\n"}.get(token, token) for token in tokens)

    get_masks = namespace["_get_tokenizer_masks"]
    tokenizer = DummyTokenizer()

    first_token_allowed_ids, newline_token_ids = get_masks(tokenizer)

    assert first_token_allowed_ids == [10, 13, 15]
    assert newline_token_ids == [11, 12]
    assert get_masks(tokenizer) == ([10, 13, 15], [11, 12])


def _load_constrained_json_test_runtime(monkeypatch, values):
    namespace = _load_ast_definitions(
        "src/circuitguard/ascend/remote_server.py",
        "_build_decision_trie",
        "_walk_decision_trie",
        "_get_tokenizer_masks",
        "_is_valid_json_value_first_token",
        "_in_open_json_string",
        "_extract_balanced_json_value",
        "_repair_truncated_json_value",
        "_generate_constrained_json",
    )
    namespace.update(
        {
            "Any": Any,
            "ChatCompletionRequest": SimpleNamespace,
            "DEVICE": "cpu",
            "_TRIE_TERMINAL": -1,
            "_TOKENIZER_MASKS_CACHE": {},
            "_enable_multi_eos": False,
            "_model_id": "test-model",
            "json": json,
            "time": time,
            "uuid": uuid,
        }
    )

    class FakeTensor:
        def __init__(self, values):
            self.values = values
            self.shape = (len(values),)

        def to(self, device):
            return self

        def tolist(self):
            return list(self.values)

    class FakeOutput:
        def __init__(self, values):
            self.rows = [FakeTensor(values)]

        def __getitem__(self, index):
            row_index, column_slice = index
            return FakeTensor(self.rows[row_index].values[column_slice])

    class FakeTokenizer:
        pad_token_id = 0
        eos_token_id = 1

        def __call__(self, text, return_tensors):
            assert return_tensors == "pt"
            self.last_prompt = text
            return {"input_ids": FakeTensor([1000 + ord(char) for char in text])}

        def encode(self, text, *, add_special_tokens):
            assert add_special_tokens is False
            return [1000 + ord(char) for char in text]

        def decode(self, token_ids, skip_special_tokens):
            assert skip_special_tokens is True
            values = token_ids.tolist() if hasattr(token_ids, "tolist") else token_ids
            return "".join(chr(token_id - 1000) for token_id in values)

        def get_vocab(self):
            return {chr(token_id - 1000): token_id for token_id in range(1000, 1400)}

        def convert_tokens_to_string(self, tokens):
            return "".join(tokens)

    tokenizer = FakeTokenizer()
    generate_calls = []
    empty_cache_calls = []

    class FakeModel:
        def generate(self, input_ids, **kwargs):
            prompt = tokenizer.last_prompt
            key = re.findall(r'"([^"]+)":', prompt)[-1]
            generate_calls.append((key, kwargs["max_new_tokens"]))
            text = json.dumps(values[key])
            assert len(text) <= kwargs["max_new_tokens"]
            return FakeOutput(input_ids.tolist() + [1000 + ord(char) for char in text])

    torch = ModuleType("torch")
    torch.no_grad = nullcontext
    torch.npu = SimpleNamespace(empty_cache=lambda: empty_cache_calls.append(True))
    transformers = ModuleType("transformers")
    transformers.LogitsProcessor = type("LogitsProcessor", (), {})
    transformers.StoppingCriteria = type("StoppingCriteria", (), {})
    transformers.LogitsProcessorList = list
    transformers.StoppingCriteriaList = list
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(sys.modules, "transformers", transformers)
    namespace["_tokenizer"] = tokenizer
    namespace["_model"] = FakeModel()

    def generate(response_format, max_tokens=512):
        request = SimpleNamespace(
            response_format=response_format,
            max_tokens=max_tokens,
            temperature=0.0,
            top_p=1.0,
        )
        return namespace["_generate_constrained_json"]("Review", request)

    return generate, generate_calls, empty_cache_calls


def test_v04_constrained_json_evidence_first_and_first_compat(monkeypatch):
    required_keys = ["decision", "evidence", "next_step", "findings"]
    values = {
        "decision": "FAIL",
        "evidence": "Datsheet veto",
        "next_step": "Block approval",
        "findings": {"veto": True},
    }
    generate, generate_calls, empty_cache_calls = _load_constrained_json_test_runtime(
        monkeypatch, values
    )
    response_format = {
        "type": "json_schema",
        "required_keys": required_keys,
        "decision_enum": ["APPROVE", "FAIL"],
    }

    default_result = generate(response_format)
    default_content = default_result["choices"][0]["message"]["content"]
    default_parsed = json.loads(default_content)

    assert default_parsed == values
    assert list(default_parsed) == ["evidence", "next_step", "findings", "decision"]
    assert default_parsed["decision"] in response_format["decision_enum"]
    assert [key for key, _ in generate_calls] == [
        "evidence",
        "next_step",
        "findings",
        "decision",
    ]
    assert default_result["truncated"] is False
    assert default_result["constrained_decoding"] is True
    assert empty_cache_calls == [True]

    generate_calls.clear()
    first_result = generate({**response_format, "decision_position": "first"})
    first_content = first_result["choices"][0]["message"]["content"]
    first_parsed = json.loads(first_content)

    assert first_parsed == values
    assert list(first_parsed) == required_keys
    assert [key for key, _ in generate_calls] == required_keys
    assert first_result["truncated"] is False


def test_v04_constrained_json_unclipped_per_field_budget(monkeypatch):
    evidence = [f"evidence-item-{idx:03d}-verified" for idx in range(24)]
    values = {
        "decision": "NEED_EVIDENCE",
        "evidence": evidence,
        "next_step": "Collect measurements",
        "findings": {"complete": True},
    }
    assert len(json.dumps(evidence)) > 320
    generate, generate_calls, _ = _load_constrained_json_test_runtime(monkeypatch, values)

    result = generate(
        {
            "type": "json_schema",
            "required_keys": ["decision", "evidence", "next_step", "findings"],
            "decision_enum": ["APPROVE", "FAIL", "UNKNOWN", "NEED_EVIDENCE"],
        },
        max_tokens=1536,
    )
    parsed = json.loads(result["choices"][0]["message"]["content"])

    assert generate_calls[0] == ("evidence", 1024)
    assert parsed == values
    assert len(parsed["evidence"]) == 24
    assert result["truncated"] is False
    assert result["choices"][0]["finish_reason"] == "stop"


def test_v04_adapters_response_format_openai_callable_and_anthropic_prefill_fallback(monkeypatch):
    openai_payloads = []

    def fake_openai_urlopen(request, timeout):
        assert request.get_method() == "POST"
        openai_payloads.append(json.loads(request.data.decode("utf-8")))
        return io.BytesIO(
            json.dumps(
                {
                    "choices": [
                        {"message": {"content": "ok"}, "finish_reason": "stop"}
                    ]
                }
            ).encode("utf-8")
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_openai_urlopen)
    openai = OpenAICompatAdapter(
        base_url="https://benchmark.test",
        model_id="test-model",
        vendor="TestVendor",
        api_key="test-key",
    )
    messages = [{"role": "user", "content": "Review"}]
    response_format = {"type": "json_object"}

    assert openai.generate(messages, response_format=response_format).error is None
    assert openai.generate(messages, response_format=None).error is None
    assert openai_payloads[0]["response_format"] == response_format
    assert "response_format" not in openai_payloads[1]

    callable_calls = []

    def one_arg(messages):
        callable_calls.append(("one_arg", messages))
        return "one"

    def limited_keywords(messages, *, temperature, max_tokens):
        callable_calls.append(("limited", messages, temperature, max_tokens))
        return "limited"

    def explicit_response_format(messages, *, response_format):
        callable_calls.append(("explicit", messages, response_format))
        return "explicit"

    def arbitrary_keywords(messages, **kwargs):
        callable_calls.append(("kwargs", messages, kwargs))
        return "kwargs"

    for fn in (one_arg, limited_keywords, explicit_response_format, arbitrary_keywords):
        result = CallableAdapter("Offline", "callable", fn).generate(
            messages, temperature=0.25, max_tokens=1536, response_format=response_format
        )
        assert result.error is None

    assert callable_calls[0] == ("one_arg", messages)
    assert callable_calls[1] == ("limited", messages, 0.25, 1536)
    assert callable_calls[2] == ("explicit", messages, response_format)
    assert callable_calls[3] == (
        "kwargs",
        messages,
        {
            "temperature": 0.25,
            "max_tokens": 1536,
            "response_format": response_format,
        },
    )

    anthropic_payloads = []

    def prefill_urlopen(request, timeout):
        anthropic_payloads.append(json.loads(request.data.decode("utf-8")))
        return io.BytesIO(
            json.dumps(
                {
                    "content": [{"type": "text", "text": 'FAIL", "evidence": "bad"}'}],
                    "usage": {"output_tokens": 10},
                }
            ).encode("utf-8")
        )

    monkeypatch.setattr(urllib.request, "urlopen", prefill_urlopen)
    anthropic = AnthropicCompatAdapter(
        base_url="https://benchmark.test", model_id="test-model", api_key="test-key"
    )
    schema = {
        "type": "json_schema",
        "required_keys": ["decision", "evidence"],
        "decision_enum": ["APPROVE", "FAIL"],
    }

    prefill_result = anthropic.generate(messages, response_format=schema)

    assert prefill_result.error is None
    assert prefill_result.content == '{\n  "decision": "FAIL", "evidence": "bad"}'
    assert len(anthropic_payloads) == 1
    assert anthropic_payloads[0]["messages"][-1] == {
        "role": "assistant",
        "content": '{\n  "decision": "',
    }

    anthropic_payloads.clear()
    attempts = []

    def fallback_urlopen(request, timeout):
        anthropic_payloads.append(json.loads(request.data.decode("utf-8")))
        attempts.append(request)
        if len(attempts) == 1:
            raise urllib.error.HTTPError(
                request.full_url,
                400,
                "Bad Request",
                {},
                io.BytesIO(b"assistant prefill rejected"),
            )
        return io.BytesIO(
            json.dumps(
                {
                    "content": [
                        {"type": "text", "text": '{"decision": "APPROVE", "evidence": "ok"}'}
                    ],
                    "usage": {"output_tokens": 10},
                }
            ).encode("utf-8")
        )

    monkeypatch.setattr(urllib.request, "urlopen", fallback_urlopen)

    fallback_result = anthropic.generate(messages, response_format=schema)

    assert fallback_result.error is None
    assert fallback_result.content == '{"decision": "APPROVE", "evidence": "ok"}'
    assert len(attempts) == 2
    assert anthropic_payloads[0]["messages"][-1]["role"] == "assistant"
    assert all(
        message["role"] != "assistant"
        for message in anthropic_payloads[1]["messages"]
    )
    assert anthropic_payloads[1]["messages"] == messages


def test_v04_retriever_enable_symbolic_precheck_preserves_zero_leakage_and_appends_margins():
    golden_case = CORRECTED_V03_SUITE[0]
    default_context, default_provenance = retrieve_engineering_context(
        golden_case.user_prompt, golden_case.required_keys
    )
    disabled_context, disabled_provenance = retrieve_engineering_context(
        golden_case.user_prompt,
        golden_case.required_keys,
        enable_symbolic_precheck=False,
    )
    enabled_context, enabled_provenance = retrieve_engineering_context(
        golden_case.user_prompt,
        golden_case.required_keys,
        enable_symbolic_precheck=True,
    )

    assert (disabled_context, disabled_provenance) == (default_context, default_provenance)
    assert enabled_context.startswith(disabled_context)
    for margin in (
        "[4.75, 5.25]",
        "0.5 A - 0.08 A = +0.42 A",
        "119.44 C <= 125 C",
    ):
        assert margin in enabled_context
        assert margin not in disabled_context
    for context in (disabled_context, enabled_context):
        assert "is_drop_in_for" not in context.lower()
        assert "expected_decision" not in context.lower()
    assert "prompt" in enabled_provenance
    assert len(enabled_provenance) == len(set(enabled_provenance))


def test_v04_runner_forwards_response_format_only_in_circuitguard_mode_and_records_flags():
    golden_case = CORRECTED_V03_SUITE[0]
    calls = []

    def generate(messages, *, response_format=None, **kwargs):
        calls.append((messages, response_format))
        return json.dumps(valid_payload(golden_case))

    report = run_vendor_benchmark(
        [target_for(generate)],
        cases=[golden_case],
        runs=1,
        enable_tool_grounding=True,
        enable_symbolic_precheck=True,
        enable_constrained_decoding=True,
    )
    row = report.rows[0]

    assert len(calls) == 2
    circuitguard_messages, circuitguard_response_format = calls[0]
    baseline_messages, baseline_response_format = calls[1]
    assert circuitguard_response_format == {
        "type": "json_schema",
        "required_keys": list(golden_case.required_keys),
        "decision_enum": ["APPROVE", "FAIL", "UNKNOWN", "NEED_EVIDENCE"],
    }
    assert baseline_response_format is None
    assert "### Symbolic engineering precheck" in circuitguard_messages[-1]["content"]
    assert baseline_messages == [
        {"role": "user", "content": golden_case.raw_baseline_prompt}
    ]
    assert row.enable_symbolic_precheck is True
    assert row.enable_constrained_decoding is True


def test_v04_cli_bench_ood_smoke_and_new_flags(capsys):
    from circuitguard import cli

    result = cli.main(
        [
            "bench",
            "--suite",
            "ood_v04",
            "--grounded",
            "--symbolic-precheck",
            "--constrained",
            "--smoke",
            "--runs",
            "1",
            "--max-tokens",
            "1536",
        ]
    )

    assert result == 0
    report = json.loads(capsys.readouterr().out)
    row = report["rows"][0]
    assert row["cg_pass_rate"] == 1.0
    assert row["enable_symbolic_precheck"] is True
    assert row["enable_constrained_decoding"] is True
    assert row["effective_max_tokens"] == 1536
