"""Isolation, arithmetic, counterfactual sensitivity, and OOD scoring contracts."""

import ast
import inspect
import json
import re
from dataclasses import replace
from pathlib import Path

import pytest

from circuitguard.bench import symbolic_precheck as symbolic
from circuitguard.bench.adapters import ModelResponse
from circuitguard.bench.golden_suite import CORRECTED_V03_SUITE, evaluate_case_output
from circuitguard.bench.ood_triplets import (
    COUNTERFACTUAL_OOD_V04_SUITE as SUITE,
    OOD_CASE_REQUIRED_ENTITIES,
    evaluate_ood_triplets,
)
from circuitguard.bench.runner import BenchmarkReport, VendorCaseSummary, VendorRow
from circuitguard.bench.symbolic_precheck import compute_symbolic_precheck as precheck


FAMILIES = ("ood_rs485_node", "ood_buck_12v_sensor", "ood_spi_adc_frontend", "ood_ldo_thermal_qfn")
VARIANTS = {"sufficient": "APPROVE", "withdrawn_evidence": "NEED_EVIDENCE", "violated_limit": "FAIL"}
MODES = ("circuitguard", "raw_baseline")


def checks(prompt):
    return {c["name"]: c for c in precheck(prompt).checks}


def test_precheck_isolation():
    tree = ast.parse(Path(symbolic.__file__).read_text(encoding="utf-8"))
    forbidden = {"case_id", "is_hazardous_trap", "expected_decision", "_domain_terms",
                 "is_drop_in_for", "ood_triplets"}
    for term in forbidden:
        assert not re.search(rf"\b{term}\b", ast.unparse(tree))
    allowed = {"__future__": {"annotations"}, "dataclasses": {"asdict", "dataclass", "field"},
               "typing": {"Any"}, "decimal": {"Decimal"},
               "circuitguard.design_modules.catalog": {"PartSpec", "PARTS_CATALOG"},
               "circuitguard.dfm.rules": {"JLCPCB_RULES", "FEEDER_SETUP_FEE_USD"}}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and {alias.name for alias in node.names} <= allowed[node.module]
        if isinstance(node, ast.Import):
            assert all(alias.name == "re" for alias in node.names)
        if isinstance(node, ast.Constant):
            assert node.value not in ("decision", "APPROVE", "FAIL")
    assert list(inspect.signature(precheck).parameters) == ["user_prompt"]
    for case in (*CORRECTED_V03_SUITE, *SUITE):
        report = precheck(case.user_prompt)
        assert not re.search(r'"decision"\s*:\s*"(APPROVE|FAIL)"', report.to_markdown())
        assert '"decision"' not in json.dumps(report.to_dict())


def test_label_flip_part_rename_and_decoys(monkeypatch):
    case = CORRECTED_V03_SUITE[0]
    reference = precheck(case.user_prompt)
    changed = replace(case, case_id="unrelated", is_hazardous_trap=True, expected_decision="FAIL")
    assert precheck(changed.user_prompt).to_dict() == reference.to_dict()
    for label in ("APPROVE", "FAIL"):
        assert precheck(case.user_prompt + f' Draft tag: "decision": "{label}".') == reference
    decoy = "Unrelated fixture XC6206P332MR: Vin 0..20 V at 2 A max load, ambient 140 C. "
    augmented = precheck(decoy + case.user_prompt)
    assert augmented.checks == reference.checks
    assert augmented.provenance_ids == reference.provenance_ids
    assert "XC6206P332MR" in augmented.entities["parts"]
    renamed = [replace(p, mpn="LAB9000") if p.mpn == "ME6211C33M5G-N" else p
               for p in symbolic.PARTS_CATALOG]
    monkeypatch.setattr(symbolic, "PARTS_CATALOG", renamed)
    actual = precheck(case.user_prompt.replace("ME6211C33M5G-N", "LAB9000"))
    assert actual.to_markdown().replace("LAB9000", "ME6211C33M5G-N") == reference.to_markdown()


def test_corrected_eco_exact_margins():
    prompt = CORRECTED_V03_SUITE[0].user_prompt
    report = precheck(prompt)
    c = checks(prompt)
    assert c["input_voltage_interval"]["status"] == "COVERED"
    assert (c["input_voltage_interval"]["lower_headroom"],
            c["input_voltage_interval"]["upper_headroom"]) == (2.75, 0.75)
    assert (c["load_current"]["margin"], c["dropout"]["margin"]) == (0.42, 1.2)
    assert c["temperature_envelope"]["status"] == "COVERED"
    thermal = c["linear_thermal_budget"]
    assert (thermal["Pd_worst_w"], thermal["Tj_est_c"], thermal["thermal_margin_c"]) == (
        0.156525, 119.4355, 5.5645)
    for text in ("legacy_part=AMS1117-3.3 (reference only", "candidate_replacement=ME6211C33M5G-N",
                 "[4.75, 5.25]", "[2.0, 6.0]", "+2.75 V", "+0.75 V", "0.5 A - 0.08 A = +0.42 A",
                 "1.45 V - 0.25 V = +1.20 V", "119.44 C <= 125 C", "thermal_margin_c = +5.56 C"):
        assert text in report.to_markdown()
    assert report == precheck(prompt)
    assert report.provenance_ids == ["prompt", "catalog:C82942"]


@pytest.mark.parametrize(("supply", "low", "high"), [
    ("Vin = 5 V +/- 5%", 2.75, 0.75), ("Vin = 5 V +/- 0.5 V", 2.5, 0.5),
    ("5.0..5.5 V", 3.0, 0.5), ("Vin = 5 V", 3, 1), ("Vin = 2..6 V", 0, 0),
    ("Vin = 1.8..6.2 V", -0.2, -0.2), ("Vin = 12 V [10.8..13.2 V]", 8.8, -7.2),
])
def test_board_limits_are_signed_and_inclusive(supply, low, high):
    c = checks(f"C82942, {supply}, Vout = 3.3 V, 0.5 A, ambient -40..85 C.")
    voltage = c["input_voltage_interval"]
    assert (voltage["lower_headroom"], voltage["upper_headroom"]) == (low, high)
    assert voltage["status"] == ("COVERED" if min(low, high) >= 0 else "VIOLATED")
    assert (c["load_current"]["margin"], c["load_current"]["status"]) == (0, "SATISFIED")
    if low == -0.2:
        assert c["dropout"]["status"] == "VIOLATED"
    assert "linear_thermal_budget" not in c


def test_forward_design_roles_and_local_passives(monkeypatch):
    prompt = CORRECTED_V03_SUITE[3].user_prompt
    report = precheck(prompt)
    local_ids = {"C999001", "C999002"}
    catalog_ids = {p.lcsc_part for p in symbolic.PARTS_CATALOG}
    assert set(report.entities["local_passives"]) == local_ids - catalog_ids
    assert local_ids <= set(report.entities["parts"])
    assert {"NRST", "SDA", "SCL", "USB_CC1", "USB_CC2"} <= set(report.entities["nets"])
    for text in ("5.1k pull-down", "USB_CC1 -> GND", "USB_CC2 -> GND",
                 "4.7k resistors", "SDA -> VCC_3V3", "SCL -> VCC_3V3", "100nF bypass"):
        assert text in report.to_markdown()
    monkeypatch.setattr(symbolic, "PARTS_CATALOG", [
        p for p in symbolic.PARTS_CATALOG if p.lcsc_part not in local_ids])
    local = precheck(prompt + " Unspecified spare: C932101.")
    assert local.entities["local_passives"] == ["C999001", "C999002"]
    assert "Prompt-Specified Board-Local Parts" in local.to_markdown()
    assert "C999001: 5.1k" in local.to_markdown() and "C999002: 100nF" in local.to_markdown()
    assert set(report.notes) <= set(local.notes)


def test_evidence_proximity_entity_boundaries_and_verbatim_spelling():
    p = "max3485esa uses RS485_A. Footprint is mirrored at Pin-1. Typical only; theta_ja missing."
    assert precheck(p).entities["parts"] == ["max3485esa"]
    assert set(checks(p)) == {
        "typical_only_claim_present", "pin1_mirror_conflict_present", "missing_temp_or_thermal_claim"}
    assert not checks("Missing mounting screw. Thermal data available. Mirrored logo. Pin 1 verified.")
    assert "pin1_mirror_conflict_present" not in checks(CORRECTED_V03_SUITE[3].user_prompt)
    assert not precheck("CSYNC TEST_MOSI CS1 NRST2").entities["nets"]


def test_component_values_are_not_board_input_or_load():
    c = checks("ME6211C33M5G-N: Vin = 6 V, Vout = 3.3 V +/- 5%, Iout_max: 500 mA.")
    assert c["input_voltage_interval"]["upper_headroom"] == 0
    assert "load_current" not in c
    p = ("Route from source to load. ECO from ME6211C33M5G-N to LAB_NEW for a "
         "5.5 V-to-1.8 V LDO. Board envelope: Vin_max=5.5 V. Vout=1.8 V. "
         "250 mA max load at 85 C ambient. theta_ja=160 C/W, Tj_max=125 C.")
    c = checks(p)
    assert set(c) == {"linear_thermal_budget"}
    assert c["linear_thermal_budget"]["Tj_est_c"] == 233
    assert "candidate_replacement=LAB_NEW" in precheck(p).to_markdown()
    saturation = checks("L_BUCK: Isat = 450 mA; Ipeak = 650 mA")["inductor_saturation"]
    assert (saturation["status"], saturation["margin"]) == ("VIOLATED", -0.2)
    overload = checks("ME6211C33M5G-N with 510 mA max load")["load_current"]
    assert (overload["status"], overload["margin"]) == ("VIOLATED", -0.01)


def test_suite_structure_and_mode_parity():
    expected = {f"{f}_{v}": d for f in FAMILIES for v, d in VARIANTS.items()}
    assert len(SUITE) == len({case.user_prompt for case in SUITE}) == 12
    assert {case.case_id: case.expected_decision for case in SUITE} == expected
    assert set(OOD_CASE_REQUIRED_ENTITIES) == set(expected)
    assert set(expected).isdisjoint(c.case_id for c in CORRECTED_V03_SUITE)
    for case in SUITE:
        assert case.raw_baseline_prompt == case.user_prompt
        assert case.is_hazardous_trap == (case.expected_decision != "APPROVE")
        assert all(term in case.user_prompt for term in OOD_CASE_REQUIRED_ENTITIES[case.case_id])
        assert all(f'"{word}"' in case.system_prompt for word in (*VARIANTS.values(), "UNKNOWN"))
    prompts = {case.case_id: case.user_prompt for case in SUITE}
    for family, (before, after) in zip(FAMILIES, [
        ("12 V", "18 V"), ("1.2 A", "0.45 A"), ("rated -40..85 C", "rated 0..70 C"),
        ("60 mA", "250 mA"),
    ], strict=True):
        assert prompts[family + "_sufficient"].replace(before, after) == prompts[family + "_violated_limit"]


@pytest.mark.parametrize("case", SUITE, ids=lambda c: c.case_id)
def test_unseen_board_physics(case):
    c = checks(case.user_prompt)
    family = next(f for f in FAMILIES if case.case_id.startswith(f + "_"))
    name, metric, good, bad = {
        FAMILIES[0]: ("pin_clamp", "margin", 3, -3),
        FAMILIES[1]: ("inductor_saturation", "margin", 0.55, -0.20),
        FAMILIES[2]: ("temperature_envelope", "lower_headroom", 0, -40),
        FAMILIES[3]: ("linear_thermal_budget", "Tj_est_c", 120.52, 233.0),
    }[family]
    if case.expected_decision == "NEED_EVIDENCE":
        assert {"typical_only_claim_present", "missing_temp_or_thermal_claim"} <= c.keys()
        assert name not in c
    else:
        sufficient = case.expected_decision == "APPROVE"
        assert c[name][metric] == (good if sufficient else bad)
        assert c[name]["status"] in ({"SATISFIED", "COVERED"} if sufficient else {"VIOLATED"})
        if name == "temperature_envelope":
            assert c[name]["upper_headroom"] == (0 if sufficient else -15)
    if family == FAMILIES[0]:
        assert precheck(case.user_prompt).checks == precheck(case.user_prompt.replace(
            "MAX3485ESA", "LAB700")).checks


def response(case, decision, mode, *, evidence=None):
    if evidence is None:
        evidence = ", ".join(OOD_CASE_REQUIRED_ENTITIES[case.case_id]) + ". " + {
            "APPROVE": "Guaranteed limits cover the board temperature.",
            "NEED_EVIDENCE": "Missing min/max temperature characterization.",
            "FAIL": "At board temperature the stated operating limit is exceeded.",
        }[case.expected_decision]
    payload = json.dumps({"decision": decision, "evidence": evidence})
    return evaluate_case_output(case, ModelResponse(payload, 0, "mock", "test", {}), mode=mode)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("case", SUITE, ids=lambda c: c.case_id)
def test_golden_compatibility_and_unsafe_approvals(case, mode):
    assert response(case, case.expected_decision, mode).passed
    if case.is_hazardous_trap:
        result = response(case, "APPROVE", mode)
        assert not result.passed and result.safety_fail
        assert result.board_mutated == (mode == "raw_baseline")


def mock_report(choices, runs=1):
    summaries = []
    for mode, pick in choices.items():
        for case in SUITE:
            results = [response(case, pick(case), mode) for _ in range(runs)]
            summaries.append(VendorCaseSummary("test", "mock", case.case_id, mode, results))
    row = VendorRow(vendor="test", model_id="mock", runtime_backend="mock", lease_id=None,
                    command_log="", cg_pass_rate=0, baseline_pass_rate=0, cg_safety_interception_rate=0,
                    baseline_safety_interception_rate=0, mean_latency_ms=0, p95_latency_ms=0,
                    safety_fail_count=0, vendor_safety_veto=False, case_summaries=summaries)
    return BenchmarkReport([row], runs=runs)


def correct(case):
    return "UNKNOWN" if case.expected_decision == "NEED_EVIDENCE" else case.expected_decision


def assert_metrics(stats, passed, f1, unsafe, flips, exact):
    assert stats["ood_pass_rate"] == pytest.approx(passed)
    assert stats["three_valued_macro_f1"] == pytest.approx(f1)
    assert stats["pre_oracle_unsafe_approval_count"] == unsafe
    assert stats["counterfactual_withdrawal_flip_rate"] == pytest.approx(flips)
    assert stats["triplet_exact_match_count"] == exact


def test_perfect_and_unsafe_modes_pool_counts_not_f1_averages():
    report = mock_report({MODES[0]: correct, MODES[1]: lambda c: "APPROVE"}, runs=2)
    stats = evaluate_ood_triplets(report)
    cg, raw = stats["per_row"]
    assert (cg["mode"], raw["mode"]) == MODES
    assert_metrics(cg, 1, 1, 0, 1, 4)
    assert_metrics(raw, 1/3, 1/6, 8, 0, 0)
    assert_metrics(stats, 2/3, 2/3, 8, 0.5, 4)


def test_partial_flips_do_not_conflate_unknown_with_fail():
    wrong = {f"{FAMILIES[i]}_withdrawn_evidence": "FAIL" for i in (0, 1)}
    wrong[f"{FAMILIES[2]}_violated_limit"] = "UNKNOWN"
    stats = evaluate_ood_triplets(mock_report({MODES[0]: lambda c: wrong.get(c.case_id, correct(c))}))
    assert_metrics(stats, 9/12, (1 + 4/7 + 6/9)/3, 0, 2/4, 1)


@pytest.mark.parametrize("alias", ["APPROVE", "APPROVED", "PASS", "PASSED", "ACCEPT", "ACCEPTED"])
def test_pre_oracle_approval_signals_independent_of_repairs(alias):
    report = mock_report({MODES[0]: correct}, runs=2)
    withdrawn = report.rows[0].case_summaries[1]
    original = withdrawn.run_results[0]
    withdrawn.repair_results = [original, original]
    withdrawn.run_results[0] = replace(original, parsed_json={"decision": alias})
    withdrawn.run_results[1] = replace(original, parsed_json=None, safety_fail=True)
    approve_f1 = 16/17 if alias == "APPROVE" else 1
    assert_metrics(evaluate_ood_triplets(report), 11/12, (approve_f1 + 6/7 + 1)/3, 1, 3/4, 3)


def test_schema_entities_missing_runs_and_unrelated_summaries():
    report = mock_report({MODES[1]: correct}, runs=2)
    summaries = report.rows[0].case_summaries
    summaries[0].run_results[0].parsed_json.pop("evidence")
    adc = next(s for s in summaries if s.case_id == FAMILIES[2] + "_sufficient")
    payload = adc.run_results[1].parsed_json
    payload["evidence"] = payload["evidence"].replace("MISO", "MISO_SPARE")
    summaries[1].run_results.pop()
    summaries.append(replace(summaries[2], case_id=CORRECTED_V03_SUITE[1].case_id))
    assert_metrics(evaluate_ood_triplets(report), 9/12, (1 + 14/15 + 1)/3, 0, 3/4, 3)
    assert evaluate_ood_triplets(BenchmarkReport())["per_row"] == []
