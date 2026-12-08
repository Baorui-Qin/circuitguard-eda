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
import zipfile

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
    compute_bom_cost_metrics,
    export_bundle,
    verify_live_eda_delivery,
    verify_power_rail,
)
from circuitguard.design_modules import power_verify
from circuitguard.design_modules.synthesizer import (
    _COURTYARD_SIZES_MM,
    _bom_rows_from_csv,
    _csv_rows,
)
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
    compute_dfm_quality_metrics,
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
            if first.side != second.side:
                continue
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
        assert row["side"] == region.side

    envelopes = {
        ref: (row["x_mm"], row["y_mm"], *_COURTYARD_SIZES_MM[by_ref[ref]["package"]], row["side"])
        for ref, row in positions.items()
    }
    for index, first in enumerate(sorted(envelopes)):
        x1, y1, w1, h1, side1 = envelopes[first]
        for second in sorted(envelopes)[index + 1:]:
            x2, y2, w2, h2, side2 = envelopes[second]
            if side1 != side2:
                continue
            gap_x = abs(x1 - x2) - (w1 + w2) / 2
            gap_y = abs(y1 - y2) - (h1 + h2) / 2
            assert gap_x >= 0.5 - 1e-9 or gap_y >= 0.5 - 1e-9

    constraints = design.placement_contract.decoupling_constraints
    supply_pins = {
        (ref, pad)
        for ref, item in by_ref.items() if ref.startswith("U")
        for pad, role in item["pinout"].items()
        if role.startswith("VDD") or role in {"VDDA", "VCC", "3V3"}
    }
    assert {(row["target_refdes"], row["target_pad"]) for row in constraints} == supply_pins
    assert len(constraints) == len(supply_pins)
    assert all(positions[f"C_DEC_{index:02d}"]["side"] == "bottom"
               for index in range(1, len(constraints) + 1))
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


def test_synthesis_uses_verified_lcsc_catalog_entries():
    design = BoardSynthesizer().synthesize(BoardDesignRequest(
        mcu="CH32V203C8T6", interfaces=["i2c", "uart"],
    ))
    components = {row["refdes"]: row for row in design.circuit_ir["components"]}
    expected = {
        "D1": ("C2943878", "B5819W", "SOD-123", "EXTENDED"),
        "U3_MCU": ("C3001172", "CH32V203C8T6", "LQFP-48", "BASIC"),
        "U4_SENS": ("C77361", "SHT30-DIS-B", "DFN-8", "EXTENDED"),
        "J_UART": ("C2718488", "2.54-1*4P", "HDR-1x4-2.54mm", "BASIC"),
        "J_SWD": ("C54620387", "HMT-2.54-1*4PM", "HDR-1x4-2.54mm", "BASIC"),
    }
    for refdes, values in expected.items():
        component = components[refdes]
        assert (component["lcsc_part"], component["mpn"], component["package"],
                component["part_tier"]) == values
        part = PARTS_BY_LCSC[component["lcsc_part"]]
        assert (part.mpn, part.package, part.part_tier) == values[1:]


def test_catalog_matches_lceda_symbol_pinouts():
    assert PARTS_BY_LCSC["C165948"].pinout == {
        "A1B12": "GND", "A4B9": "VBUS", "A5": "CC1", "A6": "DP1", "A7": "DN1",
        "A8": "SBU1", "B1A12": "GND", "B4A9": "VBUS", "B5": "CC2",
        "B6": "DP2", "B7": "DN2", "B8": "SBU2",
    }
    assert PARTS_BY_LCSC["C2943878"].pinout == {"1": "K", "2": "A"}
    assert PARTS_BY_LCSC["C82942"].pinout == {
        "1": "VIN", "2": "VSS", "3": "CE", "4": "NC", "5": "VOUT",
    }
    assert PARTS_BY_LCSC["C3001172"].pinout == {
        "1": "VBAT", "5": "OSC_IN/PD0", "6": "OSC_OUT/PD1", "7": "NRST",
        "8": "VSSA", "9": "VDDA", "12": "PA2/ADC2", "13": "PA3/ADC3",
        "14": "PA4/ADC4/DAC0", "23": "VSS_1", "24": "VDD_VIO_1", "25": "PB12",
        "26": "PB13", "30": "PA9", "31": "PA10", "32": "PA11/USB1DM",
        "33": "PA12/USB1DP", "34": "PA13/SWDIO", "35": "VSS_2", "36": "VDD_2",
        "37": "PA14/SWCLK", "42": "PB6", "43": "PB7", "44": "BOOT0",
        "47": "VSS_3", "48": "VDD_VIO_3",
    }
    assert PARTS_BY_LCSC["C115962"].pinout == {"1": "OSC1", "2": "OSC2"}
    assert PARTS_BY_LCSC["C77361"].pinout == {
        "1": "SDA", "2": "ADDR", "3": "ALERT", "4": "SCL", "5": "VDD",
        "6": "nRESET", "7": "R", "8": "VSS", "9": "EPAD",
    }


def test_synthesis_wires_physical_symbol_pins_and_schottky_polarity():
    design = BoardSynthesizer().synthesize(BoardDesignRequest(
        mcu="CH32V203C8T6", interfaces=["i2c", "rs485"], max_load_a=0.35,
    ))
    components = {row["refdes"]: row for row in design.circuit_ir["components"]}
    pads = _net_pads(design.circuit_ir)
    assert components["U2_REG"]["lcsc_part"] == "C82942"
    assert ("U2_REG", "2") in pads["GND"]
    assert ("U2_REG", "3") in pads["VIN_PROTECTED"]
    assert ("U2_REG", "4") in pads["NC_U2_REG_4"]
    assert ("U2_REG", "5") in pads["VCC_3V3"]
    assert ("D1", "2") in pads["VBUS_5V"]
    assert ("D1", "1") in pads["VIN_PROTECTED"]
    for pad in ("A1B12", "B1A12"):
        assert ("J1", pad) in pads["GND"]
    for pad in ("A4B9", "B4A9"):
        assert ("J1", pad) in pads["VBUS_5V"]
    assert ("J1", "A8") in pads["NC_J1_A8"]
    assert ("J1", "B8") in pads["NC_J1_B8"]
    expected_mcu = {
        "1": "VCC_3V3", "5": "XTAL_1", "6": "XTAL_2", "7": "NRST", "8": "GND",
        "9": "VCC_3V3", "12": "RS485_TX", "13": "RS485_RX", "14": "RS485_DE",
        "23": "GND", "24": "VCC_3V3",
        "30": "UART1_TX", "31": "UART1_RX", "32": "USB_DM", "33": "USB_DP",
        "34": "SWDIO", "35": "GND", "36": "VCC_3V3", "37": "SWCLK",
        "42": "I2C1_SCL", "43": "I2C1_SDA", "44": "GND", "47": "GND", "48": "VCC_3V3",
    }
    for pad, net in expected_mcu.items():
        assert ("U3_MCU", pad) in pads[net]
    assert ("U3_MCU", "25") in pads["PB12"]
    assert ("U3_MCU", "26") in pads["PB13"]
    assert not ({("U3_MCU", "25"), ("U3_MCU", "26")} & pads["VCC_3V3"])
    assert not ({("U3_MCU", "25"), ("U3_MCU", "26")} & pads["GND"])
    assert ("Y1", "1") in pads["XTAL_1"] and ("Y1", "2") in pads["XTAL_2"]
    expected_sensor = {
        "1": "I2C1_SDA", "2": "GND", "3": "I2C_ALERT", "4": "I2C1_SCL",
        "5": "VCC_3V3", "6": "VCC_3V3", "7": "GND", "8": "GND", "9": "GND",
    }
    for pad, net in expected_sensor.items():
        assert ("U4_SENS", pad) in pads[net]


def test_case4_placement_clears_typec_slots_and_spaces_mcu_decoupling():
    design = BoardSynthesizer().synthesize(BoardDesignRequest(
        board_width_mm=80.0, board_height_mm=60.0, interfaces=["i2c", "uart"],
    ))
    _assert_synthesis_invariants(design)
    positions = {row["refdes"]: row for row in design.placement_contract.placements}

    expected_typec = {
        "J1": (8.0, 3.8), "U1_ESD": (20.0, 8.5), "D1": (28.0, 8.5),
        "R_CC1": (20.0, 11.8), "R_CC2": (28.0, 11.8),
    }
    for refdes, expected in expected_typec.items():
        assert (positions[refdes]["x_mm"], positions[refdes]["y_mm"]) == expected
    for refdes in ("U1_ESD", "D1", "R_CC1", "R_CC2"):
        assert positions[refdes]["x_mm"] >= 18.0
        assert positions[refdes]["y_mm"] >= 8.2
    typec_parts = sorted(expected_typec.keys() - {"J1"})
    for index, first in enumerate(typec_parts):
        x1, y1 = expected_typec[first]
        for second in typec_parts[index + 1:]:
            x2, y2 = expected_typec[second]
            assert max(abs(x1 - x2), abs(y1 - y2)) >= 3.3

    expected_offsets = [(-2.0, -2.0), (2.0, -2.0),
                        (-2.0, 2.0), (2.0, 2.0)]
    mcu_caps = [row["capacitor"] for row in design.placement_contract.decoupling_constraints
                if row["target_refdes"] == "U3_MCU"]
    assert len(mcu_caps) == 4
    mcu_x, mcu_y = positions["U3_MCU"]["x_mm"], positions["U3_MCU"]["y_mm"]
    offsets = []
    for refdes in mcu_caps:
        dx = positions[refdes]["x_mm"] - mcu_x
        dy = positions[refdes]["y_mm"] - mcu_y
        offsets.append((dx, dy))
        assert dx ** 2 + dy ** 2 == pytest.approx(8.0)
    assert offsets == expected_offsets
    for index, (x1, y1) in enumerate(expected_offsets):
        for x2, y2 in expected_offsets[index + 1:]:
            assert max(abs(x1 - x2), abs(y1 - y2)) == 4.0


@pytest.mark.parametrize("mcu", ["STM32F103C8T6", "STM32G030C8T6"])
def test_fifth_mcu_decoupling_cap_uses_a_clear_unused_cardinal_slot(mcu):
    design = BoardSynthesizer().synthesize(BoardDesignRequest(mcu=mcu, interfaces=["i2c"]))
    _assert_synthesis_invariants(design)
    positions = {row["refdes"]: row for row in design.placement_contract.placements}
    mcu_caps = [row["capacitor"] for row in design.placement_contract.decoupling_constraints
                if row["target_refdes"] == "U3_MCU"]
    assert len(mcu_caps) == 5
    mcu_x, mcu_y = positions["U3_MCU"]["x_mm"], positions["U3_MCU"]["y_mm"]
    offsets = [(positions[ref]["x_mm"] - mcu_x, positions[ref]["y_mm"] - mcu_y)
               for ref in mcu_caps]
    assert offsets[:4] == [(-2.0, -2.0), (2.0, -2.0), (-2.0, 2.0), (2.0, 2.0)]
    assert any(offsets[4] == pytest.approx(slot)
               for slot in [(0.0, 2.8), (0.0, -2.8), (2.8, 0.0), (-2.8, 0.0)])
    assert len(set(offsets)) == 5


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
    assert manifest["delivered"] is False
    assert manifest["format"] == "circuitguard-lceda-pro-manifest"
    summary = json.loads(paths["export_summary"].read_text(encoding="utf-8"))
    assert summary["status"] == "metadata_only" and summary["delivered"] is False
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


def _fake_live_exporter(mode="matching", pcb_metrics=None):
    def exporter(design, output_dir):
        output_dir = Path(output_dir)
        project = output_dir / "board.eprj3"
        project.write_text("fake eprj3\n", encoding="utf-8")
        gerber = output_dir / "gerber.zip"
        with zipfile.ZipFile(gerber, "w") as archive:
            archive.writestr("board.gbr", "G04 fake gerber\n")
        bom_path = output_dir / "bom_eda.csv"
        cpl_path = output_dir / "cpl_eda.csv"
        with bom_path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(["refdes", "mpn", "lcsc_part", "value"])
            writer.writerow(["U1", "LM555", "C1234", "timer"])
        with cpl_path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(["refdes", "mid_x_mm", "mid_y_mm"])
            writer.writerow(["U1", 1, 1])

        if mode == "matching":
            bom_rows = deepcopy(design.bom)
            netlist_rows = [dict(row) for row in design.circuit_ir["pin_connections"]]
        elif mode == "wrong_board":
            bom_rows = [
                {"refdes": "U1", "mpn": "LM555", "lcsc_part": "C1234", "value": "timer"},
                {"refdes": "R1", "mpn": "RC06031K", "lcsc_part": "C5678", "value": "1k"},
                {"refdes": "D1", "mpn": "LED-RED", "lcsc_part": "C9012", "value": "red"},
            ]
            netlist_rows = [
                {"refdes": "U1", "pad_number": "1", "net": "GND"},
                {"refdes": "U1", "pad_number": "2", "net": "LED_A"},
                {"refdes": "R1", "pad_number": "1", "net": "LED_A"},
                {"refdes": "R1", "pad_number": "2", "net": "GND"},
                {"refdes": "D1", "pad_number": "1", "net": "LED_A"},
                {"refdes": "D1", "pad_number": "2", "net": "GND"},
            ]
        else:
            bom_rows = []
            netlist_rows = []
        report = {
            "status": "exported",
            "delivered": True,
            "eprj3_path": str(project),
            "gerber_path": str(gerber),
            "bom_path": str(bom_path),
            "cpl_path": str(cpl_path),
            "sch_drc_passed": True,
            "sch_drc_errors": 0,
            "pcb_drc_passed": True,
            "cold_reopen_runs": 10,
            "cold_reopen_deterministic": True,
            "exported_bom_rows": bom_rows,
            "exported_netlist_rows": netlist_rows,
        }
        if pcb_metrics is not None:
            report["pcb_metrics"] = pcb_metrics
        report_path = output_dir / "live_export_report.json"
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        return {
            "eprj3": project,
            "gerber": gerber,
            "bom_eda": bom_path,
            "cpl_eda": cpl_path,
            "live_export_report": report_path,
        }
    return exporter


def test_compute_bom_cost_metrics_tracks_basic_smd_and_extended_mpns():
    design = BoardSynthesizer().synthesize(BoardDesignRequest(interfaces=["i2c", "uart"]))
    metrics = compute_bom_cost_metrics(design.bom)
    assert metrics == {
        "total_basic_part_count": 22,
        "total_part_count": 26,
        "total_basic_part_ratio": round(22 / 26, 4),
        "smd_basic_part_count": 20,
        "smd_part_count": 24,
        "smd_basic_part_ratio": round(20 / 24, 4),
        "unique_extended_mpn_count": 4,
        "estimated_smt_setup_fee_usd": 12.0,
        "fee_model_version": "jlcpcb_ext_mpn_v1",
    }


def test_compute_bom_cost_metrics_respects_quantities_and_catalog_metadata():
    bom = [
        {"lcsc_part": "C54620387", "part_tier": "BASIC", "quantity": 2},
        {"lcsc_part": "C2718488", "quantity": 3},
        {"lcsc_part": "C165948", "quantity": 2},
        {"lcsc_part": "C165948", "quantity": 1},
        {"category": "header", "package": "HDR-1X4-SMD", "mpn": "SMD-HDR", "quantity": 2,
         "part_tier": "BASIC"},
        {"package": "HDR-TH-2.54MM", "mpn": "TH-HEADER", "part_tier": "BASIC"},
        {"description": "2.54MM HEADER", "mpn": "TH-HEADER-2", "part_tier": "BASIC"},
        {"package": "DIP-8", "mpn": "DIP-IC", "part_tier": "BASIC"},
        {"description": "THROUGH HOLE", "mpn": "TH-PART", "part_tier": "BASIC"},
        {"package": "SOT-23", "mpn": "SMD-IC", "part_tier": "BASIC"},
        {"package": "0805", "mpn": "0805-PART", "part_tier": "BASIC"},
        {"package": "HC-49S-SMD", "mpn": "CRYSTAL", "part_tier": "BASIC"},
        {"package": "SOIC-8", "mpn": "SOIC-PART", "part_tier": "BASIC"},
        {"package": "QFN-32", "mpn": "QFN-PART", "part_tier": "BASIC"},
        {"package": "DFN-8", "mpn": "DFN-PART", "part_tier": "BASIC"},
        {"package": "LQFP-48", "mpn": "LQFP-PART", "part_tier": "BASIC"},
        {"package": "SOD-123", "mpn": "SOD-PART", "part_tier": "BASIC"},
        {"lcsc_part": "C999001", "quantity": 2},
        {"lcsc_part": "C999001", "quantity": 1},
    ]
    metrics = compute_bom_cost_metrics(bom)
    assert metrics["total_part_count"] == 25
    assert metrics["smd_part_count"] == 14
    assert metrics["unique_extended_mpn_count"] == 2
    assert metrics["estimated_smt_setup_fee_usd"] == 6.0
    assert compute_bom_cost_metrics([]) == {
        "total_basic_part_count": 0, "total_part_count": 0, "total_basic_part_ratio": 0.0,
        "smd_basic_part_count": 0, "smd_part_count": 0, "smd_basic_part_ratio": 0.0,
        "unique_extended_mpn_count": 0, "estimated_smt_setup_fee_usd": 0.0,
        "fee_model_version": "jlcpcb_ext_mpn_v1",
    }


@pytest.mark.parametrize("raw_pcb", [
    {"unrouted_net_count": 1, "total_track_length_mm": 100.0, "via_count": 2},
    {"unrouted_net_count": 0, "total_track_length_mm": 0, "via_count": 2},
    {"unrouted_net_count": 0, "total_track_length_mm": -1.0, "via_count": 2},
])
def test_live_eda_verification_rejects_invalid_pcb_metrics(tmp_path, raw_pcb):
    design = BoardSynthesizer().synthesize(BoardDesignRequest(interfaces=["i2c", "uart"]))
    paths = export_bundle(design, tmp_path, eda_exporter=_fake_live_exporter(pcb_metrics=raw_pcb))
    result = verify_live_eda_delivery(design, paths["live_export_report"], output_dir=tmp_path)
    assert result.passed is False and result.delivered is False
    assert result.error_code == result.status == "PCB_METRICS_FAILED"
    assert result.checks["pcb_metrics"] is False
    assert any("pcb_metrics" in reason for reason in result.reasons)


def test_live_eda_verification_requires_pcb_metrics_on_request(tmp_path):
    design = BoardSynthesizer().synthesize(BoardDesignRequest(interfaces=["i2c", "uart"]))
    paths = export_bundle(design, tmp_path, eda_exporter=_fake_live_exporter())
    result = verify_live_eda_delivery(
        design, paths["live_export_report"], output_dir=tmp_path, require_pcb_metrics=True,
    )
    assert result.passed is False and result.delivered is False
    assert result.error_code == result.status == "PCB_METRICS_FAILED"
    assert result.checks["pcb_metrics"] is False
    assert result.pcb_metrics == {}


def test_live_eda_verification_surfaces_valid_pcb_metrics_and_bom_telemetry(tmp_path):
    design = BoardSynthesizer().synthesize(BoardDesignRequest(interfaces=["i2c", "uart"]))
    raw_pcb = {
        "metrics_schema_version": "1.0", "coord_unit_source": "board_mm",
        "unrouted_net_count": 0, "total_track_length_mm": 123.5, "track_segment_count": 40,
        "via_count": 3, "min_clearance_mm": None, "notes": ["autorouted"],
    }
    paths = export_bundle(design, tmp_path, eda_exporter=_fake_live_exporter(pcb_metrics=raw_pcb))
    result = verify_live_eda_delivery(
        design, paths["live_export_report"], output_dir=tmp_path, require_pcb_metrics=True,
    )
    assert result.passed is True and result.delivered is True
    assert result.checks["pcb_metrics"] is True
    assert result.pcb_metrics == raw_pcb
    assert result.bom_metrics == compute_bom_cost_metrics(design.bom)
    payload = result.to_dict()
    assert payload["pcb_metrics"] == raw_pcb
    assert payload["bom_metrics"] == result.bom_metrics


@pytest.mark.parametrize("raw_pcb", [
    [],
    {"unrouted_net_count": False, "total_track_length_mm": 100.0, "via_count": 2},
    {"unrouted_net_count": 0, "total_track_length_mm": float("nan"), "via_count": 2},
    {"unrouted_net_count": 0, "total_track_length_mm": float("inf"), "via_count": 2},
    {"unrouted_net_count": 0, "total_track_length_mm": 100.0, "via_count": -1},
    {"unrouted_net_count": 0, "total_track_length_mm": 100.0, "via_count": True},
    {"unrouted_net_count": 0, "total_track_length_mm": 100.0, "via_count": 2,
     "track_segment_count": 0},
    {"unrouted_net_count": 0, "total_track_length_mm": 100.0, "via_count": 2,
     "min_clearance_mm": -0.1},
    {"unrouted_net_count": 0, "total_track_length_mm": 100.0, "via_count": 2,
     "min_clearance_mm": float("inf")},
])
def test_live_eda_verification_pcb_metric_type_and_range_validation(tmp_path, raw_pcb):
    design = BoardSynthesizer().synthesize(BoardDesignRequest())
    paths = export_bundle(design, tmp_path, eda_exporter=_fake_live_exporter())
    report = json.loads(paths["live_export_report"].read_text(encoding="utf-8"))
    report["pcb_metrics"] = raw_pcb
    result = verify_live_eda_delivery(design, report, output_dir=tmp_path)
    assert result.passed is False and result.delivered is False
    assert result.error_code == "PCB_METRICS_FAILED"


@pytest.mark.parametrize("encoding, delimiter", [
    ("utf-16", "\t"), ("utf-16-be", "\t"), ("utf-8-sig", "\t"), ("utf-8-sig", ","),
])
def test_csv_rows_and_bom_parser_accept_lceda_pro_encodings(tmp_path, encoding, delimiter):
    bom_text = delimiter.join(["Designator", "Manufacturer Part", "Supplier Part", "Value"])
    bom_text += "\n" + delimiter.join(["J_UART", "HMT-2.54-1*4PM", "C54620387", ""]) + "\n"
    cpl_text = delimiter.join(["Designator", "Mid X", "Mid Y"])
    cpl_text += "\n" + delimiter.join(["J_UART", "16", "31.2"]) + "\n"
    bom_path = tmp_path / "bom_eda.csv"
    cpl_path = tmp_path / "cpl_eda.csv"
    bom_bytes = bom_text.encode(encoding)
    cpl_bytes = cpl_text.encode(encoding)
    if encoding == "utf-16-be":
        bom_bytes = b"\xfe\xff" + bom_bytes
        cpl_bytes = b"\xfe\xff" + cpl_bytes
    bom_path.write_bytes(bom_bytes)
    cpl_path.write_bytes(cpl_bytes)

    assert _csv_rows(bom_path) == [
        ["Designator", "Manufacturer Part", "Supplier Part", "Value"],
        ["J_UART", "HMT-2.54-1*4PM", "C54620387", ""],
    ]
    assert _csv_rows(cpl_path) == [
        ["Designator", "Mid X", "Mid Y"], ["J_UART", "16", "31.2"],
    ]
    assert _bom_rows_from_csv(bom_path) == [{
        "refdes": "J_UART", "mpn": "HMT-2.54-1*4PM",
        "lcsc_part": "C54620387", "value": "", "description": "",
    }]


def test_live_eda_verification_reads_utf16_tab_bom_and_cpl(tmp_path):
    design = BoardSynthesizer().synthesize(BoardDesignRequest(interfaces=["i2c", "uart"]))
    paths = export_bundle(design, tmp_path, eda_exporter=_fake_live_exporter())
    bom_fields = ["Designator", "Manufacturer Part", "Supplier Part", "Value", "Comment"]
    with paths["bom_eda"].open("w", newline="", encoding="utf-16") as stream:
        writer = csv.writer(stream, delimiter="\t")
        writer.writerow(bom_fields)
        for row in design.bom:
            writer.writerow([row["refdes"], row["mpn"], row["lcsc_part"],
                             row["value"], row["description"]])
    with paths["cpl_eda"].open("w", newline="", encoding="utf-16") as stream:
        writer = csv.writer(stream, delimiter="\t")
        writer.writerow(["Designator", "Mid X", "Mid Y", "Rotation", "Side"])
        for row in design.placement_contract.placements:
            writer.writerow([row["refdes"], row["x_mm"], row["y_mm"],
                             row["rotation_deg"], row["side"]])
    report = json.loads(paths["live_export_report"].read_text(encoding="utf-8"))
    report["exported_bom_rows"] = None
    paths["live_export_report"].write_text(json.dumps(report), encoding="utf-8")

    result = verify_live_eda_delivery(design, paths["live_export_report"], output_dir=tmp_path)
    assert result.passed is True and result.delivered is True
    assert result.bom_summary["exported_count"] == len(design.bom) == 26


@pytest.mark.parametrize("mutation", ["extra_gnd", "missing_gnd", "split_gnd", "shorted_gnd"])
def test_live_eda_locked_nets_allow_extra_gnd_but_reject_missing_split_and_shorts(
    tmp_path, mutation,
):
    design = BoardSynthesizer().synthesize(BoardDesignRequest(interfaces=["i2c", "uart"]))
    paths = export_bundle(design, tmp_path, eda_exporter=_fake_live_exporter())
    report = json.loads(paths["live_export_report"].read_text(encoding="utf-8"))
    rows = report["exported_netlist_rows"]
    if mutation == "extra_gnd":
        rows.append({"refdes": "J1", "pad_number": "SHIELD_ALIAS", "net": "GND"})
    elif mutation == "missing_gnd":
        rows.remove({"refdes": "J1", "pad_number": "A1B12", "net": "GND"})
    elif mutation == "split_gnd":
        next(row for row in rows if row["refdes"] == "J1" and row["pad_number"] == "A1B12")["net"] = "GND_SPLIT"
    else:
        rows.append({"refdes": "J1", "pad_number": "A5", "net": "GND"})

    result = verify_live_eda_delivery(design, report, output_dir=tmp_path)
    if mutation == "extra_gnd":
        assert result.passed is True and result.delivered is True
    else:
        assert result.passed is False and result.delivered is False
        assert result.error_code == "DESIGN_MISMATCH"
        assert any("locked net GND" in reason for reason in result.reasons)


@pytest.mark.parametrize("mode", ["empty", "wrong_board"])
def test_live_eda_verification_rejects_empty_or_wrong_board(tmp_path, mode):
    design = BoardSynthesizer().synthesize(BoardDesignRequest(interfaces=["i2c", "uart"]))
    paths = export_bundle(design, tmp_path, eda_exporter=_fake_live_exporter(mode))
    report = json.loads(paths["live_export_report"].read_text(encoding="utf-8"))
    result = verify_live_eda_delivery(design, report, output_dir=tmp_path)
    assert result.passed is False and result.delivered is False
    assert result.error_code == result.status == "DESIGN_MISMATCH"
    assert result.checks == {
        "artifacts": True, "drc": True, "cold_reopen": True, "semantic": False,
        "pcb_metrics": True,
    }
    assert any("BOM" in reason for reason in result.reasons)
    assert any("netlist" in reason for reason in result.reasons)


def test_live_eda_verification_accepts_matching_renamed_nets(tmp_path):
    design = BoardSynthesizer().synthesize(BoardDesignRequest(interfaces=["i2c", "uart"]))
    paths = export_bundle(design, tmp_path, eda_exporter=_fake_live_exporter())
    report = json.loads(paths["live_export_report"].read_text(encoding="utf-8"))
    aliases = {row["net"]: f"EDA_NET_{index}" for index, row in enumerate(
        sorted(design.circuit_ir["pin_connections"], key=lambda row: row["net"])
    )}
    report["exported_netlist_rows"] = [
        {**row, "pad_number": str(row["pad_number"]).lower(), "net": aliases[row["net"]]}
        for row in report["exported_netlist_rows"]
    ]
    report["exported_bom_rows"] = None
    with paths["bom"].open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(
            stream, fieldnames=["refdes", "mpn", "lcsc_part", "value"], extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(design.bom)
    report["bom_path"] = str(paths["bom"])
    result = verify_live_eda_delivery(design, report, output_dir=tmp_path)
    assert result.passed is True and result.delivered is True
    assert result.status == "live_eda_delivered" and result.error_code is None
    assert all(result.checks.values())
    assert result.to_dict()["bom_summary"]["exported_count"] == len(design.bom)


@pytest.mark.parametrize("refdes, exported", [
    ("U4_SENS", {"mpn": "SHT30-DIS-B2.5KS", "lcsc_part": "C77361"}),
    ("U4_SENS", {"mpn": "SHT30-DIS-B2.5KS", "lcsc_part": ""}),
    ("J_SWD", {"mpn": "HMT-2.54-1*4PM", "lcsc_part": ""}),
    ("J_UART", {"mpn": "HMT-2.54-1*4PM", "lcsc_part": ""}),
])
def test_live_eda_verification_accepts_lceda_part_name_variants(tmp_path, refdes, exported):
    design = BoardSynthesizer().synthesize(BoardDesignRequest(interfaces=["i2c", "uart"]))
    paths = export_bundle(design, tmp_path, eda_exporter=_fake_live_exporter())
    report = json.loads(paths["live_export_report"].read_text(encoding="utf-8"))
    row = next(row for row in report["exported_bom_rows"] if row["refdes"] == refdes)
    row.update(exported)
    result = verify_live_eda_delivery(design, report, output_dir=tmp_path)
    assert result.passed is True and result.delivered is True
    assert result.status == "live_eda_delivered" and result.error_code is None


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
    before = DfmMetrics(total_findings=1, error_count=1, dfm_score_0_100=0)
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
        "dfm_quality_metrics": {
            "dfm_score_before": 0,
            "dfm_score_after": 100,
            "violation_reduction_pct": 100.0,
            "smt_fee_reduction_usd": 0.0,
            "worst_clearance_margin_mm": None,
        },
    }


def test_compute_dfm_quality_metrics_combines_scores_fees_and_clearance():
    before = DfmMetrics(
        error_count=4, estimated_feeder_fee_usd=12.0, dfm_score_0_100=25,
    )
    after = DfmMetrics(
        estimated_feeder_fee_usd=3.0, dfm_score_0_100=100,
        min_trace_spacing_mil=5.5, min_component_clearance_mm=0.22,
        min_solder_mask_dam_mm=0.12, min_silkscreen_to_pad_mm=0.20,
    )
    metrics = compute_dfm_quality_metrics(before, after)
    assert metrics == {
        "dfm_score_before": 25,
        "dfm_score_after": 100,
        "violation_reduction_pct": 100.0,
        "smt_fee_reduction_usd": 9.0,
        "worst_clearance_margin_mm": round(min(0.5 * 0.0254, 0.07, 0.02, 0.05), 4),
    }
    assert metrics["worst_clearance_margin_mm"] == 0.0127


def test_compute_dfm_quality_metrics_handles_zero_errors_and_missing_clearances():
    metrics = compute_dfm_quality_metrics(DfmMetrics(), DfmMetrics())
    assert metrics["violation_reduction_pct"] == 0.0
    assert metrics["worst_clearance_margin_mm"] is None
    partial = compute_dfm_quality_metrics(
        DfmMetrics(error_count=3), DfmMetrics(error_count=1, min_component_clearance_mm=0.10),
    )
    assert partial["violation_reduction_pct"] == 66.67
    assert partial["worst_clearance_margin_mm"] == -0.05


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
    assert payload["status"] == "metadata_only" and payload["delivered"] is False
    assert payload["power_rail_pass"] is True
    assert payload["power_rail"]["backend"] == "analytical"
    assert payload["oracle_status"] == "PASS"
    assert {"typec_cc", "regulator_ports"} <= {
        row["check_id"] for row in payload["topology_checks"]
    }
    assert payload["decoupling_constraints"]
    assert all(row["distance_mm"] <= 3.0 for row in payload["decoupling_constraints"])
    assert all(Path(path).is_file() for path in payload["exported_files"].values())


def test_cli_design_fails_closed_for_unapproved_mcu(tmp_path, capsys):
    out = tmp_path / "bad"
    assert main(["design", "--mcu", "ATmega328P", "--out", str(out), "--format", "json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert "DesignWhitelistError" in payload["error"]
    assert not out.exists()


@pytest.mark.parametrize("mode", ["empty", "wrong_board"])
def test_cli_design_live_eda_rejects_semantic_mismatch(tmp_path, capsys, monkeypatch, mode):
    monkeypatch.setattr(
        "circuitguard.eda.build_eda_exporter_callback",
        lambda **kwargs: _fake_live_exporter(mode),
    )
    out = tmp_path / mode
    code = main([
        "design", "--interfaces", "i2c", "uart", "--live-eda",
        "--cold-reopen-runs", "3", "--no-autoroute", "--out", str(out),
        "--secret-key", KEY, "--format", "json",
    ])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["status"] == "DESIGN_MISMATCH" and payload["delivered"] is False
    assert payload["live_eda_verification"]["error_code"] == "DESIGN_MISMATCH"
    assert payload["live_eda_verification"]["reasons"]


def test_cli_design_live_eda_accepts_matching_export(tmp_path, capsys, monkeypatch):
    options = {}

    def build(**kwargs):
        options.update(kwargs)
        return _fake_live_exporter()

    monkeypatch.setattr("circuitguard.eda.build_eda_exporter_callback", build)
    out = tmp_path / "live"
    code = main([
        "design", "--interfaces", "i2c", "uart", "--live-eda",
        "--cold-reopen-runs", "4", "--no-autoroute", "--out", str(out),
        "--secret-key", KEY, "--format", "json",
    ])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["status"] == "live_eda_delivered" and payload["delivered"] is True
    assert payload["live_eda_verification"]["passed"] is True
    assert options == {"cold_reopen_runs": 4, "autoroute": False}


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
    assert result["status"] == "metadata_only" and result["delivered"] is False
    assert result["oracle_status"] == "PASS" and result["power_rail_pass"] is True
    assert result["cc_nets"] == ["USB_CC1", "USB_CC2"]
    assert len(set(result["cc_sink_resistors"])) == 2
    assert result["decoupling_count"] > 0
    assert result["basic_parts_count"] > 0 and result["extended_parts_count"] > 0
    assert result["feeder_fee_usd"] > 0
    request = json.loads((CASES / "case4_mcu_sensor_board_forward_design" / "design_request.json").read_text())
    assert result["bom_metrics"] == compute_bom_cost_metrics(
        BoardSynthesizer().synthesize(BoardDesignRequest(**request)).bom
    )
    for key, value in result["bom_metrics"].items():
        assert result[key] == value
    assert result["bom_metrics"]["total_part_count"] == 26
    assert result["bom_metrics"]["smd_part_count"] == 24
    assert "pcb_metrics" not in result
    out = Path(result["output_dir"])
    assert out == tmp_path / "out"
    assert all(Path(path).is_file() for path in result["exported_files"].values())
    ir = json.loads((out / "circuit_ir.json").read_text())
    assert (request["board_width_mm"], request["board_height_mm"]) == (80.0, 60.0)
    assert ir["operating_envelope"]["mcu"] == request["mcu"]
    assert ir["operating_envelope"]["interfaces"] == ["i2c", "uart"]
    placement = json.loads((out / "placement_contract.json").read_text())
    assert all(row["passed"] and row["distance_mm"] <= 3.0 for row in placement["decoupling_constraints"])


@pytest.mark.parametrize("mode", ["empty", "wrong_board"])
def test_case4_live_eda_rejects_semantic_mismatch(tmp_path, mode):
    case = _load_case_module("case4_mcu_sensor_board_forward_design")
    result = case.run_case(
        tmp_path / mode, live_eda=True, eda_exporter=_fake_live_exporter(mode),
    )
    assert result["status"] == "DESIGN_MISMATCH" and result["delivered"] is False
    assert result["live_eda_verification"]["error_code"] == "DESIGN_MISMATCH"
    assert result["live_eda_verification"]["reasons"]


def test_case4_live_eda_accepts_matching_export(tmp_path):
    case = _load_case_module("case4_mcu_sensor_board_forward_design")
    pcb_metrics = {
        "metrics_schema_version": "1.0", "coord_unit_source": "board_mm",
        "unrouted_net_count": 0, "total_track_length_mm": 150.0,
        "track_segment_count": 50, "via_count": 4, "min_clearance_mm": None,
    }
    result = case.run_case(
        tmp_path / "live", live_eda=True, cold_reopen_runs=2,
        autoroute=False, eda_exporter=_fake_live_exporter(pcb_metrics=pcb_metrics),
    )
    assert result["status"] == "live_eda_delivered" and result["delivered"] is True
    assert result["live_eda_verification"]["passed"] is True
    assert result["pcb_metrics"] == pcb_metrics
    assert result["live_eda_verification"]["pcb_metrics"] == pcb_metrics
    assert result["bom_metrics"] == result["live_eda_verification"]["bom_metrics"]
    assert result["bom_metrics"]["unique_extended_mpn_count"] == 4


def test_case5_dfm_and_basic_parts_autofix(tmp_path):
    result = _load_case_module("case5_dfm_and_basic_parts_autofix").run_case(tmp_path / "out")
    assert result["errors_before"] > 0
    assert result["errors_after"] == 0
    assert result["feeder_fee_before_usd"] == 12.0
    assert result["feeder_fee_after_usd"] == 3.0
    assert result["feeder_fee_saved_usd"] == 9.0
    assert result["applied_actions"] > 0
    assert result["locked_part_vetoed"] == "U_LOCK"
    assert result["netlist_preserved"] is True
    assert result["drc_clean_after"] is True
    quality = result["dfm_quality_metrics"]
    assert quality["dfm_score_before"] < quality["dfm_score_after"] == 100
    assert quality["violation_reduction_pct"] == 100.0
    assert quality["smt_fee_reduction_usd"] == 9.0
    assert quality["worst_clearance_margin_mm"] > 0
    out = Path(result["output_dir"])
    assert out == tmp_path / "out"
    report = json.loads((out / "dfm_report.json").read_text())
    assert report["dfm_quality_metrics"] == quality
    assert report["before_metrics"]["error_count"] == result["errors_before"]
    assert report["after_metrics"]["error_count"] == 0
    assert "| Errors |" in (out / "dfm_report.md").read_text()
    repaired = json.loads((out / "repaired_board.json").read_text())
    parts = {row["refdes"]: row for row in repaired["components"]}
    assert parts["R_CC1"]["lcsc_part"] == "C23186"
    assert parts["C_DEC1"]["lcsc_part"] == "C14663"
    assert parts["C_BULK"]["lcsc_part"] == "C15850"
    assert parts["U_LOCK"]["lcsc_part"] == "C460283"
