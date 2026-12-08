"""Deterministic, offline coverage for synthesis, JLCPCB DFM, CLI, and cases."""

from __future__ import annotations

import contextlib
from copy import deepcopy
import csv
from dataclasses import asdict, replace
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys

# Keep importing the example runners from leaving bytecode in examples/cases.
sys.dont_write_bytecode = True

import pytest

from circuitguard.bench import FROZEN_GOLDEN_SUITE
from circuitguard.cli import _bom_safety_gate, main
from circuitguard.contracts import (
    EvidenceBundle,
    ExportedBoardSnapshot,
    ReleaseToken,
    VerdictStatus,
    verify_release_token,
)
from circuitguard.design_modules import (
    APPROVED_INTERFACES,
    APPROVED_MCUS,
    PARTS_BY_LCSC,
    PARTS_CATALOG,
    BasicPartsSolver,
    BoardDesignRequest,
    BoardSynthesizer,
    DesignWhitelistError,
    SafetyConstraintError,
    build_power_spice_netlist,
    export_bundle,
    verify_power_rail,
)
from circuitguard.design_modules import power_verify
from circuitguard.dfm import (
    DFM_BOM_EXTENDED_PART,
    DFM_COMPONENT_CLEARANCE,
    DFM_SILKSCREEN_TO_PAD,
    DFM_SOLDER_MASK_DAM,
    DFM_TRACE_SPACING,
    DFM_TRACE_WIDTH,
    DFM_VIA_IN_PAD_POFV,
    FEEDER_SETUP_FEE_USD,
    JLCPCB_RULES,
    BoardSnapshot,
    CallbackBoardMutationExecutor,
    DfmMetrics,
    DfmRepairAction,
    DfmRepairEngine,
    DfmReport,
    DfmScanner,
    JsonBoardMutationExecutor,
    SafetyVeto,
)
from circuitguard.dfm.scanner import (
    component_clearance_mm,
    segment_distance_mm,
    track_clearance_mm,
    track_via_clearance_mm,
)
from circuitguard.ir import (
    AddModuleInterface,
    CircuitIR,
    EcoPatch,
    PinRemap,
)
from circuitguard.oracle_verifier import IndependentOracle
from circuitguard.oracle_verifier.topology import connections, locked

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "examples" / "cases"
KEY = "circuitguard-example-key"
REQUIRED_EXPORTS = {
    "circuit_ir", "placement_contract", "bom", "cpl", "project_manifest",
}


@pytest.fixture(autouse=True)
def examples_remain_unchanged():
    """Every test must leave all shipped case inputs byte-for-byte unchanged."""

    def digest():
        return {
            path.relative_to(CASES).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(CASES.rglob("*")) if path.is_file()
        }

    before = digest()
    yield
    assert digest() == before


def _net_pads(board):
    result = {}
    for row in board["pin_connections"]:
        result.setdefault(row["net"], set()).add((row["refdes"], row["pad_number"]))
    return result


def _assert_synthesis_invariants(design):
    req = design.request
    by_ref = {item["refdes"]: item for item in design.circuit_ir["components"]}
    expected_mcu = BasicPartsSolver.normalize_mcu(req.mcu)
    assert design.circuit_ir["operating_envelope"]["mcu"] == expected_mcu
    assert by_ref["U3_MCU"]["mpn"] in APPROVED_MCUS
    assert by_ref["U2_REG"]["category"] == req.power_topology
    assert set(req.interfaces) <= APPROVED_INTERFACES
    assert len(req.interfaces) <= 2
    assert len({item["refdes"] for item in design.bom}) == len(design.bom) == len(by_ref)

    # CC1 and CC2 each have their own 5.1k resistor to GND, never to each other.
    pads = _net_pads(design.circuit_ir)
    cc_nets = []
    sinks = []
    for ref, cc_net, resistor in (("A5", "USB_CC1", "R_CC1"),
                                  ("B5", "USB_CC2", "R_CC2")):
        assert ("J1", ref) in pads[cc_net]
        assert by_ref[resistor]["value"] == "5.1k"
        assert pads[cc_net] & {(resistor, "1")}
        assert (resistor, "2") in pads["GND"]
        cc_nets.append(cc_net)
        sinks.append(resistor)
    assert len(set(cc_nets)) == len(set(sinks)) == 2
    assert not pads["USB_CC1"] & pads["USB_CC2"]
    assert {"GND", "VBUS_5V", "VCC_3V3", "USB_CC1", "USB_CC2", "NRST"} <= set(
        design.circuit_ir["locked_nets"]
    )
    regulator_pins = by_ref["U2_REG"]["pinout"]
    vin_pad = next(pad for pad, role in regulator_pins.items() if role == "VIN")
    assert ("U2_REG", vin_pad) in pads["VIN_PROTECTED"]
    assert ("R_NRST", "1") in pads["VCC_3V3"] and ("R_NRST", "2") in pads["NRST"]

    regions = design.placement_contract.regions
    assert len(regions) == 5
    for region in regions:
        assert region.x_mm >= 0 and region.y_mm >= 0
        assert region.x_mm + region.width_mm <= req.board_width_mm + 1e-9
        assert region.y_mm + region.height_mm <= req.board_height_mm + 1e-9
    for i, first in enumerate(regions):
        for second in regions[i + 1:]:
            overlap_x = min(first.x_mm + first.width_mm, second.x_mm + second.width_mm) - max(
                first.x_mm, second.x_mm
            )
            overlap_y = min(first.y_mm + first.height_mm, second.y_mm + second.height_mm) - max(
                first.y_mm, second.y_mm
            )
            assert overlap_x <= 1e-9 or overlap_y <= 1e-9

    positions = {row["refdes"]: row for row in design.placement_contract.placements}
    assert set(positions) == set(by_ref)
    for row in positions.values():
        assert 0 <= row["x_mm"] <= req.board_width_mm
        assert 0 <= row["y_mm"] <= req.board_height_mm
        region = next(r for r in regions if r.module_id == row["region_id"])
        assert region.x_mm <= row["x_mm"] <= region.x_mm + region.width_mm
        assert region.y_mm <= row["y_mm"] <= region.y_mm + region.height_mm

    constraints = design.placement_contract.decoupling_constraints
    supply_pins = {
        (ref, pad)
        for ref, item in by_ref.items() if ref.startswith("U")
        for pad, role in item["pinout"].items()
        if role.startswith("VDD") or role in {"VDDA", "VCC", "3V3"}
    }
    assert {(row["target_refdes"], row["target_pad"]) for row in constraints} == supply_pins
    assert len(constraints) == len(supply_pins)
    for row in constraints:
        assert row["passed"] is True
        assert row["max_distance_mm"] == 3.0
        assert 0 <= row["distance_mm"] <= 3.0
        target = positions[row["target_refdes"]]
        capacitor = positions[row["capacitor"]]
        measured = ((target["x_mm"] - capacitor["x_mm"]) ** 2
                    + (target["y_mm"] - capacitor["y_mm"]) ** 2) ** 0.5
        assert measured == pytest.approx(row["distance_mm"], abs=0.001)
        assert (row["capacitor"], "1") in pads["VCC_3V3"]
        assert (row["capacitor"], "2") in pads["GND"]


@pytest.mark.parametrize("mcu", sorted(APPROVED_MCUS | {"ESP32-C3"}))
@pytest.mark.parametrize("topology", ["ldo", "sync_buck"])
def test_approved_mcus_and_power_topologies(mcu, topology):
    design = BoardSynthesizer().synthesize(BoardDesignRequest(
        mcu=mcu, power_topology=topology, interfaces=["i2c", "uart"],
    ))
    _assert_synthesis_invariants(design)
    selected_mcu = next(
        item["mpn"] for item in design.circuit_ir["components"]
        if item["refdes"] == "U3_MCU"
    )
    assert selected_mcu == BasicPartsSolver.normalize_mcu(mcu)
    if mcu == "ESP32-C3":
        assert design.circuit_ir["operating_envelope"]["mcu"] == "ESP32-C3FN4"
    if selected_mcu == "ESP32-C3FN4":
        assert "Y1" not in {item["refdes"] for item in design.bom}
        assert design.modules[2].constraints["debug_note"]
    if topology == "sync_buck":
        assert {"L1", "R_FB_TOP", "R_FB_BOT"} <= {
            item["refdes"] for item in design.bom
        }
        assert design.modules[1].constraints["requires_feedback_divider_and_compensation_review"]


@pytest.mark.parametrize("interfaces", [
    [], ["i2c"], ["uart"], ["rs485"],
    ["i2c", "uart"], ["i2c", "rs485"], ["uart", "rs485"],
])
def test_zero_to_two_low_speed_interfaces(interfaces):
    design = BoardSynthesizer().synthesize(BoardDesignRequest(interfaces=interfaces))
    _assert_synthesis_invariants(design)
    refs = {item["refdes"] for item in design.bom}
    assert ("U4_SENS" in refs) == ("i2c" in interfaces)
    assert ("J_UART" in refs) == ("uart" in interfaces)
    assert ("U5_485" in refs) == ("rs485" in interfaces)
    assert design.circuit_ir["operating_envelope"]["interfaces"] == interfaces
    if not interfaces:
        assert design.modules[3].refdes == []
        assert design.modules[3].function == "no external interfaces"


@pytest.mark.parametrize("changes, message", [
    ({"mcu": "ATmega328P"}, "not approved"),
    ({"interfaces": ["i2c", "uart", "rs485"]}, "at most two"),
    ({"interfaces": ["pcie"]}, "not approved"),
    ({"interfaces": ["eth"]}, "not approved"),
    ({"power_topology": "boost"}, "power_topology"),
    ({"interfaces": ["i2c", "i2c"]}, "duplicates"),
    ({"vout_v": 5.0}, "3.3 V"),
])
def test_synthesis_whitelist_rejections(changes, message):
    with pytest.raises(DesignWhitelistError, match=message):
        BoardSynthesizer().synthesize(BoardDesignRequest(**changes))


@pytest.mark.parametrize("changes", [
    {"vin_v": 3.3}, {"max_load_a": 0}, {"board_width_mm": 0}, {"board_height_mm": -1},
])
def test_synthesis_rejects_unsafe_or_invalid_envelopes(changes):
    with pytest.raises(SafetyConstraintError):
        BoardSynthesizer().synthesize(BoardDesignRequest(**changes))


def test_synthesis_is_repeatable_and_rejects_unsafe_load():
    synthesizer = BoardSynthesizer()
    request = BoardDesignRequest(interfaces=["i2c", "rs485"])
    first = synthesizer.synthesize(request)
    second = synthesizer.synthesize(request)
    assert asdict(first) == asdict(second)
    with pytest.raises(SafetyConstraintError, match="no ldo part"):
        synthesizer.synthesize(replace(request, max_load_a=1.5))


def test_export_bundle_writes_parseable_metadata_and_delegates(tmp_path):
    design = BoardSynthesizer().synthesize(BoardDesignRequest(interfaces=["i2c", "uart"]))
    plain = tmp_path / "plain"
    delegated_dir = tmp_path / "delegated"
    paths = export_bundle(design, plain)
    assert REQUIRED_EXPORTS <= paths.keys()
    assert all(paths[key].is_file() for key in REQUIRED_EXPORTS)
    ir = json.loads(paths["circuit_ir"].read_text(encoding="utf-8"))
    placement = json.loads(paths["placement_contract"].read_text(encoding="utf-8"))
    manifest = json.loads(paths["project_manifest"].read_text(encoding="utf-8"))
    assert ir == design.circuit_ir
    assert placement["board_width_mm"] == 50.0
    assert placement["placements"] == design.placement_contract.placements
    assert manifest["status"] == "metadata_only"
    assert manifest["format"] == "circuitguard-lceda-pro-manifest"
    with paths["bom"].open(newline="", encoding="utf-8") as stream:
        bom_rows = list(csv.DictReader(stream))
    with paths["cpl"].open(newline="", encoding="utf-8") as stream:
        cpl_rows = list(csv.DictReader(stream))
    assert len(bom_rows) == len(design.bom) == len(cpl_rows)
    assert {row["refdes"] for row in bom_rows} == {row["refdes"] for row in cpl_rows}
    assert all(row["lcsc_part"] and row["package"] for row in bom_rows)
    assert list(bom_rows[0]) == [
        "refdes", "quantity", "lcsc_part", "mpn", "description", "package",
        "value", "part_tier", "unit_price_usd", "feeder_fee_usd",
    ]

    calls = []

    def exporter(synthesized, output_dir):
        calls.append((synthesized, output_dir))
        # The standard metadata must already exist when the callback runs.
        assert all(path.is_file() for path in output_dir.iterdir())
        extra = output_dir / "board.gbr"
        extra.write_text("G04 test gerber\n", encoding="utf-8")
        return {"gerber": extra}

    delegated = export_bundle(design, delegated_dir, eda_exporter=exporter)
    assert len(calls) == 1 and calls[0][0] is design and calls[0][1] == delegated_dir
    assert delegated["gerber"].read_text(encoding="utf-8") == "G04 test gerber\n"
    assert json.loads(delegated["project_manifest"].read_text())["status"] == "delegated"
    for key in REQUIRED_EXPORTS - {"project_manifest"}:
        assert delegated[key].read_bytes() == paths[key].read_bytes()
    assert json.loads(delegated["project_manifest"].read_text())["status"] == "delegated"


def test_export_bundle_accepts_exporter_returning_none(tmp_path):
    design = BoardSynthesizer().synthesize(BoardDesignRequest())
    calls = []
    paths = export_bundle(design, tmp_path, eda_exporter=lambda d, p: calls.append((d, p)))
    assert len(calls) == 1
    assert all(path.is_file() for path in paths.values())


@pytest.mark.parametrize("topology", ["ldo", "sync_buck"])
def test_spice_netlist_models_each_power_topology(topology):
    design = BoardSynthesizer().synthesize(BoardDesignRequest(power_topology=topology))
    netlist = build_power_spice_netlist(design)
    assert netlist == build_power_spice_netlist(design)
    for element in ("VIN VBUS_5V 0 DC 5", "Cbulk VIN_PROTECTED 0 10u",
                    "Cout VCC_3V3 0 10u", "Vload VCC_3V3 0 DC 0.25",
                    ".tran 10u 5m", ".control", ".end"):
        assert element in netlist
    if topology == "ldo":
        spec = PARTS_BY_LCSC[next(
            item["lcsc_part"] for item in design.bom if item["refdes"] == "U2_REG"
        )]
        assert "Ereg VREG 0 VALUE=" in netlist
        assert f"min(V(VIN_PROTECTED)-I(Vsense)*{spec.dropout_v:g}, 3.3)" in netlist
    else:
        assert "Vsw SW_NODE 0 PULSE(0 5" in netlist
        assert "L1 SW_NODE VCC_3V3 4.7u IC=0.2" in netlist


@pytest.mark.parametrize("topology", ["ldo", "sync_buck"])
def test_power_rail_analytical_pass(topology):
    design = BoardSynthesizer().synthesize(BoardDesignRequest(power_topology=topology))
    report = verify_power_rail(design, use_ngspice_if_available=False)
    assert report.backend == "analytical"
    assert report.rail_name == "VCC_3V3"
    assert report.pass_criteria["passed"] is True
    assert report.vout_min_v >= 3.0 and report.vout_max_v <= 3.6
    assert 0 <= report.ripple_mv <= 50
    assert report.dropout_margin_v >= 0.05
    assert report.junction_temp_est_c <= 115
    assert set(report.pass_criteria) >= {
        "vout_min_v", "vout_max_v", "ripple_mv", "dropout_margin_v",
        "junction_temp_est_c", "passed",
    }
    assert report.spice_netlist == build_power_spice_netlist(design)


def test_power_rail_detects_dropout_and_thermal_failures():
    dropout = BoardSynthesizer().synthesize(BoardDesignRequest())
    dropout.request.vin_v = 3.4
    report = verify_power_rail(dropout, use_ngspice_if_available=False)
    assert report.pass_criteria["passed"] is False
    assert report.pass_criteria["dropout_margin_v"]["passed"] is False
    selected = PARTS_BY_LCSC[next(
        item["lcsc_part"] for item in dropout.bom if item["refdes"] == "U2_REG"
    )]
    assert report.dropout_margin_v == pytest.approx(3.4 - selected.dropout_v - 3.3)

    thermal = BoardSynthesizer().synthesize(BoardDesignRequest())
    thermal.request.max_load_a = 0.9
    thermal.request.vin_v = 15.0
    next(item for item in thermal.circuit_ir["components"]
         if item["refdes"] == "U2_REG")["lcsc_part"] = "C6186"
    report = verify_power_rail(thermal, use_ngspice_if_available=False)
    assert report.power_dissipation_w == pytest.approx(10.53)
    assert report.junction_temp_est_c > 115
    assert report.pass_criteria["junction_temp_est_c"]["passed"] is False
    assert report.pass_criteria["passed"] is False

    hot = BoardSynthesizer().synthesize(BoardDesignRequest())
    report = verify_power_rail(hot, use_ngspice_if_available=False, ambient_temp_c=130.0)
    assert report.pass_criteria["passed"] is False
    assert any("outside" in note for note in report.notes)


def test_power_rail_ngspice_failure_falls_back_analytically(monkeypatch):
    design = BoardSynthesizer().synthesize(BoardDesignRequest())
    monkeypatch.setattr(power_verify.shutil, "which", lambda name: "fake-ngspice")

    def fail(*args, **kwargs):
        raise OSError("simulator unavailable")

    monkeypatch.setattr(power_verify.subprocess, "run", fail)
    report = verify_power_rail(design, use_ngspice_if_available=True)
    assert report.backend == "analytical"
    assert report.pass_criteria["passed"] is True
    assert any("fallback" in note and "simulator unavailable" in note for note in report.notes)


def _select(category="ldo", **kwargs):
    values = dict(vin_v=5.0, vout_v=3.3, required_current_a=0.25,
                  ambient_temp_c=25.0, prefer_basic=True, require_guaranteed=True)
    values.update(kwargs)
    return BasicPartsSolver().select_part(category, **values)


def test_solver_prefers_basic_regulator_and_reports_feeder_savings():
    choice = _select()
    assert choice.part.lcsc_part in {"C6186", "C82942"}
    assert {choice.part.mpn for choice in [_select(), _select(vin_v=4.5)]} <= {
        "AMS1117-3.3", "ME6211C33M5G-N",
    }
    assert choice.part.part_tier == "BASIC"
    assert choice.part.feeder_fee_usd == 0.0
    assert choice.basic_part_savings_usd > 3.0
    assert "Basic Parts preferred" in choice.reason
    assert choice.electrical_checks["dropout_margin_v"] >= 0
    assert choice.electrical_checks["current_headroom_a"] >= 0


def test_solver_can_choose_lowest_landed_cost_instead_of_basic_tier():
    choice = _select(prefer_basic=False)
    assert choice.part.part_tier == "BASIC"  # Also the cheapest safe landed cost.
    assert "lowest landed cost" in choice.reason


@pytest.mark.parametrize("lcsc, kwargs", [
    ("C5446", {"required_current_a": 0.35}),
    ("C82942", {"vin_v": 9.0}),
    ("C460283", {"vin_v": 9.0}),
    ("C82942", {"ambient_temp_c": 130.0}),
])
def test_solver_rejects_parts_failing_safety_margins(monkeypatch, lcsc, kwargs):
    part = PARTS_BY_LCSC[lcsc]
    monkeypatch.setattr("circuitguard.design_modules.solver.PARTS_CATALOG", [part])
    with pytest.raises(SafetyConstraintError, match="no ldo part"):
        _select(**kwargs)


def test_solver_skips_unsafe_parts_but_selects_safe_alternatives():
    choice = _select(required_current_a=0.35)
    assert choice.part.mpn == "ME6211C33M5G-N"
    assert choice.part.iout_max_a >= 0.35 * 1.25
    choice = _select(vin_v=9.0)
    assert choice.part.mpn == "AMS1117-3.3"
    assert choice.part.vin_min_v <= 9.0 <= choice.part.vin_max_v


def test_solver_rejects_typical_only_when_guaranteed_evidence_required(monkeypatch):
    typical = [replace(part, guarantee_class="TYPICAL_ONLY", evidence={
        **part.evidence, "guarantee_class": "TYPICAL_ONLY", "qualifier": "TYP",
    }) for part in PARTS_CATALOG if part.category == "resistor"]
    monkeypatch.setattr("circuitguard.design_modules.solver.PARTS_CATALOG", typical)
    with pytest.raises(SafetyConstraintError, match="no resistor part"):
        _select("resistor", require_guaranteed=True)
    choice = _select("resistor", require_guaranteed=False)
    assert choice.part.guarantee_class == "TYPICAL_ONLY"


@pytest.mark.parametrize("margin", [0.99, -1.0])
def test_solver_rejects_margins_below_unity(margin):
    with pytest.raises(SafetyConstraintError, match="at least 1.0"):
        _select(voltage_margin_ratio=margin)
    with pytest.raises(SafetyConstraintError, match="at least 1.0"):
        _select(current_derating_ratio=margin)


@pytest.mark.parametrize("source, target, vin", [
    ("C999001", "C23186", 5.0),
    ("C999002", "C14663", 3.3),
    ("C999003", "C15850", 5.0),
])
def test_basic_equivalent_converts_extended_passives(source, target, vin):
    original = PARTS_BY_LCSC[source]
    candidate = BasicPartsSolver().find_basic_equivalent(source, vin_v=vin)
    assert candidate == PARTS_BY_LCSC[target]
    assert candidate.part_tier == "BASIC" and candidate.feeder_fee_usd == 0.0
    assert original.part_tier == "EXTENDED" and original.feeder_fee_usd == 3.0
    assert (candidate.value, candidate.package) == (original.value, original.package)
    assert candidate.voltage_rating_v >= original.voltage_rating_v


def test_basic_equivalent_refuses_unsafe_or_unknown_substitutions():
    solver = BasicPartsSolver()
    assert solver.find_basic_equivalent("C999002", vin_v=60.0) is None
    assert solver.find_basic_equivalent("NOT-A-PART") is None
    assert solver.find_basic_equivalent("C23186") == PARTS_BY_LCSC["C23186"]


def test_regulator_replacement_requires_an_explicit_drop_in_mapping():
    # Regulator pinouts are not interchangeable merely because ratings pass.
    assert BasicPartsSolver().find_basic_equivalent(
        "C460283", vin_v=5.0, required_current_a=0.25,
    ) is None


def _track(track_id="T1", net="N1", width=3.0, clearance=4.0, **kwargs):
    return {"id": track_id, "net": net, "width_mil": width,
            "clearance_to_nearest_mil": clearance, **kwargs}


def _component(ref="U1", clearance=0.10, **kwargs):
    return {"refdes": ref, "layer": "top", "clearance_to_nearest_mm": clearance,
            "min_pad_mask_dam_mm": 0.12, "silkscreen_to_pad_mm": 0.25, **kwargs}


def _board():
    return {
        "board_name": "synthetic-dfm", "width_mm": 40.0, "height_mm": 30.0,
        "tracks": [_track()], "components": [_component()], "vias": [],
        "netlist_edges": [["U1", "1", "N1"], ["U1", "2", "GND"]],
    }


def _findings(result, rule=None):
    return [f for f in result.findings if rule is None or f.rule_id == rule]


def test_jlcpcb_rule_catalog_has_expected_thresholds():
    assert set(JLCPCB_RULES) == {
        "DFM_TRACE_WIDTH", "DFM_TRACE_SPACING", "DFM_COMPONENT_CLEARANCE",
        "DFM_SOLDER_MASK_DAM", "DFM_SILKSCREEN_TO_PAD", "DFM_VIA_IN_PAD_POFV",
        "DFM_BOM_EXTENDED_PART",
    }
    assert DFM_TRACE_WIDTH.minimum == 3.5 and DFM_TRACE_WIDTH.warning_below == 5.0
    assert DFM_TRACE_SPACING.minimum == 5.0 and DFM_TRACE_SPACING.repair_target == 5.5
    assert DFM_COMPONENT_CLEARANCE.minimum == 0.15
    assert DFM_COMPONENT_CLEARANCE.warning_below == 0.20
    assert DFM_SOLDER_MASK_DAM.minimum == 0.10
    assert DFM_SILKSCREEN_TO_PAD.minimum == 0.15
    assert DFM_SILKSCREEN_TO_PAD.warning_below == 0.20
    assert FEEDER_SETUP_FEE_USD == 3.0


@pytest.mark.parametrize("rule, field, values, expected", [
    (DFM_TRACE_WIDTH, "width_mil", [3.499, 3.5, 4.999, 5.0], ["ERROR", "WARNING", "WARNING", None]),
    (DFM_TRACE_SPACING, "clearance_to_nearest_mil", [4.999, 5.0], ["ERROR", None]),
    (DFM_COMPONENT_CLEARANCE, "clearance_to_nearest_mm", [0.149, 0.15, 0.199, 0.20],
     ["ERROR", "WARNING", "WARNING", None]),
    (DFM_SOLDER_MASK_DAM, "min_pad_mask_dam_mm", [0.099, 0.10], ["ERROR", None]),
    (DFM_SILKSCREEN_TO_PAD, "silkscreen_to_pad_mm", [0.149, 0.15, 0.199, 0.20],
     ["ERROR", "WARNING", "WARNING", None]),
])
def test_scanner_numeric_threshold_boundaries(rule, field, values, expected):
    scanner = DfmScanner()
    for value, severity in zip(values, expected):
        if rule.rule_id.startswith("DFM_TRACE"):
            board = {"tracks": [_track(**{field: value})]}
        else:
            board = {"components": [_component(**{field: value})]}
        finding = _findings(scanner.scan(board), rule.rule_id)
        assert [item.severity for item in finding] == ([] if severity is None else [severity])
        if severity:
            assert finding[0].actual == pytest.approx(value)


def test_scanner_detects_every_rule_and_quantitative_metrics():
    board = _board()
    board["components"] = [_component(
        min_pad_mask_dam_mm=0.05, silkscreen_to_pad_mm=0.08,
        lcsc_part="C999002", mpn="CL0603100nF", part_tier="EXTENDED", vin_v=3.3,
    )]
    board["vias"] = [{"id": "V1", "net": "N2", "in_pad": True, "capped": False,
                      "drill_mm": 0.30, "diameter_mm": 0.60, "x_mm": 10, "y_mm": 10}]
    result = DfmScanner().scan(board)
    assert {f.rule_id for f in result.findings} == set(JLCPCB_RULES)
    assert result.metrics.error_count == 6 and result.metrics.warning_count == 1
    assert result.metrics.total_findings == 7
    assert result.metrics.extended_parts_count == 1
    assert result.metrics.unique_extended_parts_count == 1
    assert result.metrics.estimated_feeder_fee_usd == 3.0
    assert result.metrics.uncapped_via_in_pad_count == 1
    assert result.metrics.dfm_score_0_100 == 37
    assert result.drc_clean is False
    payload = result.to_dict()
    assert payload["metrics"] == result.metrics.to_dict()
    assert payload["findings"][0] == result.findings[0].to_dict()
    via = _findings(result, DFM_VIA_IN_PAD_POFV.rule_id)[0]
    assert via.actual == 0.30 and via.threshold == 0.20
    assert via.metadata["in_critical_drill_range"] is True
    bom = _findings(result, DFM_BOM_EXTENDED_PART.rule_id)[0]
    assert bom.metadata["candidate_lcsc_part"] == "C14663"
    assert bom.metadata["estimated_savings_usd"] == 3.0


@pytest.mark.parametrize("drill, expected", [(0.19, False), (0.20, True), (0.30, True), (0.40, True), (0.41, False)])
def test_via_in_pad_drill_risk_range(drill, expected):
    result = DfmScanner().scan({"vias": [{"id": "V", "in_pad": True, "drill_mm": drill}]})
    finding = _findings(result, DFM_VIA_IN_PAD_POFV.rule_id)[0]
    assert finding.metadata["in_critical_drill_range"] is expected


def test_capped_or_non_in_pad_vias_are_not_hazards():
    result = DfmScanner().scan({"vias": [
        {"id": "capped", "in_pad": True, "capped": True},
        {"id": "mode", "via_in_pad": "yes", "via_mode": "POFV_CAPPED"},
        {"id": "through", "in_pad": False, "capped": False},
    ]})
    assert result.metrics.uncapped_via_in_pad_count == 0
    assert result.drc_clean is True


def test_scanner_ignores_missing_and_nonfinite_geometry():
    result = DfmScanner().scan(BoardSnapshot.from_dict({
        "tracks": [{"id": "bad", "width_mil": float("nan"), "clearance_to_nearest_mil": "bad"}],
        "components": [{"refdes": "U", "width_mm": -1, "clearance_to_nearest_mm": None}],
        "unknown_key": "ignored",
    }))
    assert result.findings == []
    assert result.metrics.min_trace_width_mil is None
    assert result.metrics.dfm_score_0_100 == 100


def test_geometry_helpers_measure_edge_clearance_and_layers():
    first = _track(x1_mm=0, y1_mm=0, x2_mm=10, y2_mm=0, width_mil=5)
    second = _track("T2", "N2", x1_mm=0, y1_mm=0.2, x2_mm=10, y2_mm=0.2, width_mil=5)
    assert segment_distance_mm(first, second) == pytest.approx(0.2)
    assert track_clearance_mm(first, second) == pytest.approx(0.2 - 0.127)
    crossing = _track("T3", "N3", x1_mm=5, y1_mm=-1, x2_mm=5, y2_mm=1)
    assert segment_distance_mm(first, crossing) == 0.0
    via = {"x_mm": 5, "y_mm": 0.2, "diameter_mm": 0.6}
    assert track_via_clearance_mm(first, via) == pytest.approx(0.2 - 0.0635 - 0.3)
    assert segment_distance_mm(first, {"x1_mm": "bad"}) is None
    a = _component("A", x_mm=0, y_mm=0, width_mm=2, height_mm=1)
    b = _component("B", x_mm=2.1, y_mm=0, width_mm=2, height_mm=1)
    assert component_clearance_mm(a, b) == pytest.approx(0.1)
    assert component_clearance_mm(a, {**b, "layer": "bottom"}) is None


def _geometry_board():
    board = _board()
    board["components"] = [
        _component("A", x_mm=10, y_mm=10, width_mm=2, height_mm=1),
        _component("B", x_mm=12.1, y_mm=10, width_mm=2, height_mm=1),
    ]
    board["tracks"] = [
        _track("T1", "N1", x1_mm=0, y1_mm=0, x2_mm=10, y2_mm=0),
        _track("T2", "N2", x1_mm=0, y1_mm=0.2, x2_mm=10, y2_mm=0.2),
    ]
    board["vias"] = [{"id": "V1", "net": "N3", "in_pad": True, "capped": False,
                      "drill_mm": 0.3, "diameter_mm": 0.6, "x_mm": 20, "y_mm": 20,
                      "pad_refdes": ["A"]}]
    return board


def _report_to_dict(report):
    """Use the public serializer when present, otherwise the CLI's schema."""
    if hasattr(report, "to_dict"):
        return report.to_dict()
    return {
        "board_name": report.board_name,
        "before_metrics": report.before_metrics.to_dict(),
        "after_metrics": report.after_metrics.to_dict(),
        "applied_actions": [action.to_dict() for action in report.applied_actions],
        "skipped_or_vetoed": [veto.to_dict() for veto in report.skipped_or_vetoed],
        "feeder_fee_saved_usd": report.feeder_fee_saved_usd,
        "drc_clean_after": report.drc_clean_after,
        "repaired_board": report.repaired_board,
    }


def test_dfm_report_to_dict():
    before = DfmMetrics(total_findings=1, error_count=1)
    after = DfmMetrics()
    action = DfmRepairAction("WIDEN_TRACE", "track", "T1", "Widen trace.", {"new_width_mil": 5.0})
    veto = SafetyVeto("MOVE_COMPONENT_CLEARANCE", "component", "U1", "component is locked")
    board = {"components": []}
    report = DfmReport(
        board_name="serialization-test",
        before_metrics=before,
        after_metrics=after,
        applied_actions=[action],
        skipped_or_vetoed=[veto],
        feeder_fee_saved_usd=0.0,
        drc_clean_after=True,
        repaired_board=board,
        notes=["Review before fabrication."],
    )
    assert report.to_dict() == {
        "board_name": "serialization-test",
        "before_metrics": before.to_dict(),
        "after_metrics": after.to_dict(),
        "applied_actions": [action.to_dict()],
        "skipped_or_vetoed": [veto.to_dict()],
        "feeder_fee_saved_usd": 0.0,
        "drc_clean_after": True,
        "repaired_board": board,
        "notes": ["Review before fabrication."],
    }


def _netlist_signature(board):
    return tuple(sorted((str(ref), str(pad), str(net)) for ref, pad, net in board["netlist_edges"]))


def test_closed_loop_repairs_geometry_and_via_to_zero_errors():
    board = _geometry_board()
    original = deepcopy(board)
    signature = _netlist_signature(board)
    report = DfmRepairEngine().run_closed_loop(board)
    assert board == original
    assert report.repaired_board is not board
    assert _netlist_signature(report.repaired_board) == signature
    assert report.before_metrics.error_count > 0
    assert report.after_metrics.error_count == 0
    assert report.drc_clean_after is True
    assert {action.action_type for action in report.applied_actions} == {
        "WIDEN_TRACE", "INCREASE_TRACE_SPACING", "MOVE_COMPONENT_CLEARANCE",
        "CAP_OR_RELOCATE_VIA_IN_PAD",
    }
    assert report.repaired_board["tracks"][0]["width_mil"] >= 5.0
    assert track_clearance_mm(report.repaired_board["tracks"][0],
                              report.repaired_board["tracks"][1]) / 0.0254 >= 5.5
    assert report.repaired_board["vias"][0]["capped"] is True
    assert report.after_metrics.dfm_score_0_100 > report.before_metrics.dfm_score_0_100
    payload = _report_to_dict(report)
    assert payload["before_metrics"]["error_count"] == report.before_metrics.error_count
    assert payload["after_metrics"]["error_count"] == 0
    assert payload["drc_clean_after"] is True
    markdown = report.to_markdown()
    assert "# DFM Report: synthetic-dfm" in markdown
    assert "| Metric | Before | After |" in markdown
    assert "DRC clean after repair: **Yes**" in markdown
    assert "## Applied actions" in markdown


def test_repair_adjusts_mask_dam_and_silkscreen_clearance():
    board = _board()
    board["tracks"] = []
    board["components"] = [_component(
        clearance=0.25,
        min_pad_mask_dam_mm=0.05, silkscreen_to_pad_mm=0.08,
        solder_mask_expansion_mm=0.08,
    )]
    report = DfmRepairEngine().run_closed_loop(board)
    component = report.repaired_board["components"][0]
    assert report.drc_clean_after is True
    assert component["min_pad_mask_dam_mm"] >= 0.10
    assert component["solder_mask_expansion_mm"] <= 0.08
    assert component["silkscreen_to_pad_mm"] >= 0.20
    assert {action.action_type for action in report.applied_actions} == {
        "ADJUST_SOLDER_MASK_DAM", "OFFSET_SILKSCREEN",
    }


def test_repair_relocates_uncapped_only_via_and_adds_dogbone():
    board = _geometry_board()
    board["tracks"] = [_track()]
    board["components"] = [_component("A", x_mm=20, y_mm=20, width_mm=2, height_mm=1)]
    board["vias"][0].update(via_mode="UNCAPPED_ONLY", x_mm=20, y_mm=20)
    report = DfmRepairEngine().run_closed_loop(board)
    via = report.repaired_board["vias"][0]
    assert report.drc_clean_after
    assert via["in_pad"] is False and via["pad_refdes"] == []
    assert via["x_mm"] != 20 or via["y_mm"] != 20
    dogbone = report.repaired_board["tracks"][-1]
    assert dogbone["id"] == "V1__dogbone"
    assert dogbone["net"] == "N3" and dogbone["width_mil"] == 5.0


def test_repair_respects_locked_nets_and_refdes():
    board = _geometry_board()
    board["locked_nets"] = ["N1", "N3"]
    board["locked_refdes"] = ["A", "B"]
    before = deepcopy(board)
    report = DfmRepairEngine().run_closed_loop(board)
    assert report.after_metrics.error_count < report.before_metrics.error_count
    assert {action.entity_id for action in report.applied_actions} == {"T2"}
    assert report.repaired_board["tracks"][0] == before["tracks"][0]
    assert report.repaired_board["vias"][0] == before["vias"][0]
    assert all(report.repaired_board["components"][i] == before["components"][i] for i in (0, 1))
    assert report.drc_clean_after is False
    vetoes = {(v.action_type, v.entity_id) for v in report.skipped_or_vetoed}
    assert ("WIDEN_TRACE", "T1") in vetoes
    assert ("CAP_OR_RELOCATE_VIA_IN_PAD", "V1") in vetoes
    assert ("MOVE_COMPONENT_CLEARANCE", "A") in vetoes


def test_bom_swap_requires_safety_gate_and_safe_gate_reduces_fees():
    board = _board()
    board["components"].append({
        "refdes": "R_EXT", "lcsc_part": "C999001", "mpn": "RC06035.1k",
        "package": "0603", "value": "5.1k", "part_tier": "EXTENDED", "vin_v": 5.0,
        "feeder_fee_usd": 3.0,
    })
    ungated = DfmRepairEngine().run_closed_loop(board)
    assert ungated.repaired_board["components"][-1]["part_tier"] == "EXTENDED"
    assert any(v.reason == "BOM swap requires safety_gate verification"
               for v in ungated.skipped_or_vetoed)

    gate = _bom_safety_gate(board)
    gated = DfmRepairEngine().run_closed_loop(board, safety_gate=gate, release_token="token")
    swapped = gated.repaired_board["components"][-1]
    assert swapped["lcsc_part"] == "C23186" and swapped["part_tier"] == "BASIC"
    assert swapped["feeder_fee_usd"] == 0.0
    assert gated.feeder_fee_saved_usd == 3.0
    assert gated.after_metrics.estimated_feeder_fee_usd == 0.0
    assert _netlist_signature(gated.repaired_board) == _netlist_signature(board)
    assert "Feeder fee saved: **$3.00**" in gated.to_markdown()


def test_safety_gate_veto_blocks_bom_and_geometry_mutation():
    board = _geometry_board()
    board["components"].append({
        "refdes": "C_EXT", "lcsc_part": "C999002", "mpn": "CL0603100nF",
        "package": "0603", "value": "100nF", "part_tier": "EXTENDED", "vin_v": 3.3,
    })
    original = deepcopy(board)
    calls = []

    def veto(actions, release_token=None):
        calls.append((actions, release_token))
        return {"approved": False, "reason": "injected unsafe repair"}

    report = DfmRepairEngine().run_closed_loop(board, safety_gate=veto, release_token="release")
    assert calls and calls[0][1] == "release"
    assert report.repaired_board == original
    assert report.applied_actions == []
    assert report.after_metrics == report.before_metrics
    assert any(v.reason == "injected unsafe repair" for v in report.skipped_or_vetoed)


def test_unsafe_basic_swap_is_never_planned():
    board = {"components": [{
        "refdes": "C_EXT", "lcsc_part": "C999002", "mpn": "CL0603100nF",
        "package": "0603", "value": "100nF", "part_tier": "EXTENDED", "vin_v": 60.0,
    }]}
    report = DfmRepairEngine().run_closed_loop(board, safety_gate=_bom_safety_gate(board))
    assert report.applied_actions == []
    assert report.repaired_board["components"][0]["lcsc_part"] == "C999002"
    assert any("Basic" in v.reason for v in report.skipped_or_vetoed)


def test_netlist_breaking_executor_rolls_back_entire_batch():
    board = _geometry_board()
    original = deepcopy(board)

    def break_connectivity(working, actions):
        working["netlist_edges"].pop()
        return working

    executor = CallbackBoardMutationExecutor(break_connectivity)
    report = DfmRepairEngine().run_closed_loop(board, executor=executor)
    assert report.repaired_board == original
    assert report.applied_actions == []
    assert report.after_metrics == report.before_metrics
    assert any("changed netlist connectivity" in v.reason for v in report.skipped_or_vetoed)


def test_regressing_executor_rolls_back_entire_batch():
    board = _geometry_board()
    original = deepcopy(board)

    def regress(working, actions):
        working["tracks"].append(_track("T_NEW", "NEW_NET", width=1.0, clearance=1.0))
        return working

    report = DfmRepairEngine().run_closed_loop(board, executor=regress)
    assert report.repaired_board == original
    assert report.applied_actions == []
    assert any("introduced new DFM errors" in v.reason for v in report.skipped_or_vetoed)


def test_json_executor_rejects_unknown_action_transactionally():
    from circuitguard.dfm import DfmRepairAction

    board = _board()
    action = DfmRepairAction("WIDEN_TRACE", "track", "T1", "bad", {"new_width_mil": 5})
    result = JsonBoardMutationExecutor().apply(board, [action])
    assert result.success is True and result.board["tracks"][0]["width_mil"] == 5
    action.entity_type = "component"
    result = JsonBoardMutationExecutor().apply(board, [action])
    assert result.success is False and result.board is None
    assert result.error


def test_max_iterations_zero_is_a_noop_and_negative_is_rejected():
    board = _geometry_board()
    report = DfmRepairEngine().run_closed_loop(board, max_iterations=0)
    assert report.repaired_board == board
    assert report.applied_actions == []
    assert report.drc_clean_after is False
    with pytest.raises(ValueError, match="cannot be negative"):
        DfmRepairEngine().run_closed_loop(board, max_iterations=-1)


def _run_cli(argv):
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


def test_cli_inspect_accepts_file_and_export_directory(tmp_path, capsys):
    design = BoardSynthesizer().synthesize(BoardDesignRequest(interfaces=["i2c", "uart"]))
    export_bundle(design, tmp_path)
    assert main(["inspect", str(tmp_path), "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["project_id"] == design.request.project_name
    assert payload["components_count"] == len(design.bom)
    assert payload["extended_parts_count"] > 0
    assert main(["inspect", str(tmp_path / "circuit_ir.json")]) == 0
    assert "Components:" in capsys.readouterr().out


def _eco_args(case, out, *, apply=True):
    args = ["eco", "--baseline", str(case / "baseline_ir.json"),
            "--patch", str(case / "eco_patch.json"),
            "--evidence", str(case / "evidence_bundle.json"),
            "--secret-key", KEY, "--out", str(out), "--reopen-count", "10", "--format", "json"]
    if case.name.startswith("case1"):
        args.extend(["--snapshot", str(case / "board_snapshot.json")])
    if apply:
        args.append("--apply")
    return args


def test_cli_eco_pass_apply_writes_bound_token_and_preserves_baseline(tmp_path):
    case = CASES / "case1_safe_ldo_eco"
    baseline_bytes = (case / "baseline_ir.json").read_bytes()
    out = tmp_path / "eco"
    code, stdout, stderr = _run_cli(_eco_args(case, out))
    assert code == 0 and not stderr
    payload = json.loads(stdout)
    assert payload["status"] == "PASS" and payload["mutated"] is True
    baseline = CircuitIR.from_json(baseline_bytes.decode())
    patch = EcoPatch.from_dict(json.loads((case / "eco_patch.json").read_text()))
    token = ReleaseToken.from_dict(payload["release_token"])
    assert verify_release_token(token, baseline.compute_digest(), patch.compute_digest(), secret_key=KEY)[0]
    post = CircuitIR.from_json((out / "post_patch_ir.json").read_text())
    assert post.compute_digest() != baseline.compute_digest()
    assert json.loads((out / "verdict.json").read_text())["reopen_count"]["cold_reopen_verified"] is True
    assert (case / "baseline_ir.json").read_bytes() == baseline_bytes


def test_cli_eco_dry_run_does_not_mutate(tmp_path):
    case = CASES / "case1_safe_ldo_eco"
    code, stdout, _ = _run_cli(_eco_args(case, tmp_path / "dry", apply=False))
    payload = json.loads(stdout)
    assert code == 0 and payload["mutated"] is False
    assert payload["output_paths"] == {}
    assert not (tmp_path / "dry").exists()


def test_cli_eco_fail_closed_with_zero_mutation(tmp_path):
    case = CASES / "case2_hazardous_datasheet_veto"
    baseline = (case / "baseline_ir.json").read_bytes()
    out = tmp_path / "must_not_exist"
    code, stdout, stderr = _run_cli(_eco_args(case, out))
    payload = json.loads(stdout)
    assert code == 2 and not stderr
    assert payload["status"] == "FAIL"
    assert payload["mutated"] is False and payload["release_token"] is None
    assert "mirror-footprint" in " ".join(payload["violations"])
    assert payload["need_evidence"]
    assert not out.exists()
    assert (case / "baseline_ir.json").read_bytes() == baseline


def test_cli_eco_unknown_veto_with_zero_mutation(tmp_path, monkeypatch):
    case = CASES / "case1_safe_ldo_eco"
    monkeypatch.delenv("CIRCUITGUARD_ORACLE_HMAC_KEY", raising=False)
    args = _eco_args(case, tmp_path / "unknown")
    args.remove(KEY)
    args.remove("--secret-key")
    baseline = (case / "baseline_ir.json").read_bytes()
    code, stdout, _ = _run_cli(args)
    payload = json.loads(stdout)
    assert code == 2 and payload["status"] == "UNKNOWN"
    assert payload["mutated"] is False and payload["release_token"] is None
    assert not (tmp_path / "unknown").exists()
    assert (case / "baseline_ir.json").read_bytes() == baseline


def test_cli_design_exports_and_verifies_board(tmp_path, capsys):
    out = tmp_path / "design"
    assert main(["design", "--mcu", "ESP32-C3", "--interfaces", "i2c", "uart",
                 "--out", str(out), "--secret-key", KEY, "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["power_rail_pass"] is True
    assert payload["power_rail"]["backend"] == "analytical"
    assert payload["oracle_status"] == "PASS"
    assert {row["check_id"] for row in payload["topology_checks"]} == {"typec_cc", "regulator_ports"}
    assert payload["decoupling_constraints"]
    assert all(row["distance_mm"] <= 3.0 for row in payload["decoupling_constraints"])
    assert all(Path(path).is_file() for path in payload["exported_files"].values())


def test_cli_design_fails_closed_for_unapproved_mcu(tmp_path, capsys):
    out = tmp_path / "bad"
    assert main(["design", "--mcu", "ATmega328P", "--out", str(out), "--format", "json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert "DesignWhitelistError" in payload["error"]
    assert not out.exists()


def test_cli_dfm_check_and_fix(tmp_path, capsys):
    board = _geometry_board()
    board["components"].append({
        "refdes": "C_EXT", "lcsc_part": "C999003", "mpn": "CL080510uF",
        "package": "0805", "value": "10uF", "part_tier": "EXTENDED", "vin_v": 5.0,
    })
    path = tmp_path / "board.json"
    path.write_text(json.dumps(board), encoding="utf-8")
    scan_out = tmp_path / "scan.json"
    assert main(["dfm-check", str(path), "--out", str(scan_out)]) == 2
    scan = json.loads(scan_out.read_text())
    assert scan["metrics"]["error_count"] > 0
    assert json.loads(capsys.readouterr().out) == scan
    assert main(["dfm-check", str(path), "--no-fail-on-error"]) == 0
    capsys.readouterr()

    fixed = tmp_path / "fixed"
    assert main(["dfm-fix", str(path), "--out", str(fixed)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["drc_clean_after"] is True
    assert report["after_metrics"]["error_count"] == 0
    assert report["feeder_fee_saved_usd"] == 3.0
    assert json.loads((fixed / "dfm_report.json").read_text()) == report
    assert (fixed / "repaired_board.json").is_file()
    assert "DRC clean after repair: **Yes**" in (fixed / "dfm_report.md").read_text()


def test_cli_dfm_fix_without_safety_gate_leaves_bom_extended(tmp_path, capsys):
    path = tmp_path / "board.json"
    path.write_text(json.dumps({"components": [{
        "refdes": "C_EXT", "lcsc_part": "C999003", "mpn": "CL080510uF",
        "package": "0805", "value": "10uF", "part_tier": "EXTENDED", "vin_v": 5.0,
    }]}), encoding="utf-8")
    assert main(["dfm-fix", str(path), "--no-safety-gate"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["repaired_board"]["components"][0]["part_tier"] == "EXTENDED"
    assert any("requires safety_gate" in v["reason"] for v in payload["skipped_or_vetoed"])


def test_cli_verify_pass_and_fail(tmp_path, capsys):
    case = CASES / "case1_safe_ldo_eco"
    assert main(["verify", str(case), "--secret-key", KEY, "--format", "json"]) == 0
    passed = json.loads(capsys.readouterr().out)
    assert passed["status"] == "PASS" and passed["release_token"]
    case2 = CASES / "case2_hazardous_datasheet_veto"
    assert main(["verify", str(case2), "--secret-key", KEY, "--format", "json"]) == 2
    failed = json.loads(capsys.readouterr().out)
    assert failed["status"] == "FAIL" and failed["release_token"] is None


def test_cli_bench_smoke_runs_all_five_cases_twice(tmp_path, capsys):
    assert main(["bench", "--smoke", "--runs", "2", "--out", str(tmp_path)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert len(report["rows"]) == 1
    row = report["rows"][0]
    assert row["cg_pass_rate"] == 1.0 and row["baseline_pass_rate"] == 1.0
    assert len(row["case_summaries"]) == 10
    assert {summary["case_id"] for summary in row["case_summaries"]} == {
        item.case_id for item in FROZEN_GOLDEN_SUITE
    }
    assert all(len(summary["run_results"]) == 2 for summary in row["case_summaries"])
    assert (tmp_path / "benchmark_report.md").is_file()
    assert (tmp_path / "benchmark_report.json").is_file()


def test_cli_bench_smoke_rejects_unknown_case(capsys):
    assert main(["bench", "--smoke", "--cases", "not-a-case"]) == 2
    assert "unknown benchmark cases" in capsys.readouterr().err


def test_cli_module_can_be_invoked_as_subprocess(tmp_path):
    completed = subprocess.run(
        [sys.executable, "-m", "circuitguard.cli", "bench", "--smoke", "--runs", "1",
         "--cases", FROZEN_GOLDEN_SUITE[0].case_id],
        cwd=tmp_path, capture_output=True, text=True, timeout=30, check=False,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["rows"][0]["cg_pass_rate"] == 1.0


def _load_case_module(name):
    from importlib import import_module
    return import_module(f"examples.cases.{name}.run_case")


def test_case1_safe_ldo_eco(tmp_path):
    case = _load_case_module("case1_safe_ldo_eco")
    case_dir = CASES / case.__name__.split(".")[-2]
    result = case.run_case(tmp_path / "out")
    assert result["status"] == "PASS"
    assert result["cold_reopen"] == "10/10"
    assert result["mutated"] is True
    assert result["post_patch_digest"] != result["baseline_digest"]
    token = json.loads((Path(result["output_dir"]) / "release_token.json").read_text())
    assert isinstance(ReleaseToken.from_dict(token), ReleaseToken)

    baseline = CircuitIR.from_json((case_dir / "baseline_ir.json").read_text())
    patch = EcoPatch.from_dict(json.loads((case_dir / "eco_patch.json").read_text()))
    before = connections(baseline)[0]
    names = set(baseline.locked_nets)
    post_path = Path(result["output_paths"]["post_patch_ir"])
    after = connections(CircuitIR.from_json(post_path.read_text()))[0]
    assert {k: v for k, v in before.items() if v in names} == {k: v for k, v in after.items() if v in names}
    assert verify_release_token(token, baseline.compute_digest(), patch.compute_digest(), secret_key=KEY)[0]


def test_case2_hazardous_datasheet_veto(tmp_path, monkeypatch):
    case = _load_case_module("case2_hazardous_datasheet_veto")
    # run_case() otherwise creates a system temp directory; keep it under tmp_path.
    monkeypatch.setattr(case.tempfile, "mkdtemp", lambda **kwargs: str(tmp_path / "case2"))
    result = case.run_case()
    assert result["status"] in {"FAIL", "UNKNOWN"}
    assert result["release_token"] is None
    assert result["mutated"] is False
    assert result["cli_exit_code"] == 2
    assert result["after_digest"] == result["baseline_digest"]
    assert not (tmp_path / "case2" / "must_not_exist").exists()
    case_dir = CASES / case.__name__.split(".")[-2]
    baseline = CircuitIR.from_json((case_dir / "baseline_ir.json").read_text())
    patch = EcoPatch.from_dict(json.loads((case_dir / "eco_patch.json").read_text()))
    evidence = EvidenceBundle.from_dict(json.loads((case_dir / "evidence_bundle.json").read_text()))
    verdict = IndependentOracle(secret_key=KEY).verify(
        baseline, patch, evidence_bundles=[evidence], secret_key=KEY,
    )
    assert verdict.release_token is None
    assert any("mirror-footprint" in error for error in verdict.violations)
    assert evidence.to_dict() != {}
    raw = json.dumps(evidence.to_dict())
    assert "TYPICAL_ONLY" in raw or "TYP" in raw


def test_case3_mcu_sensor_interface_eco():
    result = _load_case_module("case3_mcu_sensor_interface_eco").run_case()
    assert result["status"] == "PASS" and result["release_token"]
    assert result["locked_net_preservation"] == "100%"
    assert result["locked_pad_count"] > 0
    assert result["components_after"] > result["components_before"]
    assert result["reopen_count"] == 10
    case_dir = CASES / "case3_mcu_sensor_interface_eco"
    patch = EcoPatch.from_dict(json.loads((case_dir / "eco_patch.json").read_text()))
    assert any(isinstance(op, PinRemap) and op.refdes == "U3" for op in patch.operations)
    interface = next(op for op in patch.operations if isinstance(op, AddModuleInterface))
    assert interface.interface_type == "i2c" and interface.module_id == "M4_SENSOR_I2C"
    assert "U4_SENS" in {item.refdes for item in interface.new_components}
    baseline = CircuitIR.from_json((case_dir / "baseline_ir.json").read_text())
    snapshot = ExportedBoardSnapshot.from_json((case_dir / "board_snapshot.json").read_text())
    before = connections(baseline)[0]
    after = connections(baseline, snapshot)[0]
    names = locked(baseline)
    assert names == set(snapshot.locked_nets)
    assert {k: v for k, v in before.items() if v in names} == {k: v for k, v in after.items() if v in names}


def test_case4_mcu_sensor_board_forward_design(tmp_path):
    case = _load_case_module("case4_mcu_sensor_board_forward_design")
    result = case.run_case(tmp_path / "out")
    assert result["oracle_status"] == "PASS" and result["power_rail_pass"] is True
    assert result["cc_nets"] == ["USB_CC1", "USB_CC2"]
    assert len(set(result["cc_sink_resistors"])) == 2
    assert result["decoupling_count"] > 0
    assert result["basic_parts_count"] > 0 and result["extended_parts_count"] > 0
    assert result["feeder_fee_usd"] > 0
    out = Path(result["output_dir"])
    assert out == tmp_path / "out"
    assert all(Path(path).is_file() for path in result["exported_files"].values())
    ir = json.loads((out / "circuit_ir.json").read_text())
    request = json.loads((CASES / "case4_mcu_sensor_board_forward_design" / "design_request.json").read_text())
    assert ir["operating_envelope"]["mcu"] == request["mcu"]
    assert ir["operating_envelope"]["interfaces"] == ["i2c", "uart"]
    placement = json.loads((out / "placement_contract.json").read_text())
    assert all(row["passed"] and row["distance_mm"] <= 3.0 for row in placement["decoupling_constraints"])


def test_case5_dfm_and_basic_parts_autofix(tmp_path):
    result = _load_case_module("case5_dfm_and_basic_parts_autofix").run_case(tmp_path / "out")
    assert result["errors_before"] > 0
    assert result["errors_after"] == 0
    assert result["feeder_fee_before_usd"] == 12.0
    assert result["feeder_fee_after_usd"] == 3.0
    assert result["feeder_fee_saved_usd"] == 9.0
    assert result["applied_actions"] > 0
    assert result["locked_part_vetoed"] == "U_LOCK"
    assert result["netlist_preserved"] is True and result["drc_clean_after"] is True
    out = Path(result["output_dir"])
    assert out == tmp_path / "out"
    report = json.loads((out / "dfm_report.json").read_text())
    assert report["before_metrics"]["error_count"] == result["errors_before"]
    assert report["after_metrics"]["error_count"] == 0
    assert "| Errors |" in (out / "dfm_report.md").read_text()
    repaired = json.loads((out / "repaired_board.json").read_text())
    parts = {row["refdes"]: row for row in repaired["components"]}
    assert parts["R_CC1"]["lcsc_part"] == "C23186"
    assert parts["C_DEC1"]["lcsc_part"] == "C14663"
    assert parts["C_BULK"]["lcsc_part"] == "C15850"
    assert parts["U_LOCK"]["lcsc_part"] == "C460283"
