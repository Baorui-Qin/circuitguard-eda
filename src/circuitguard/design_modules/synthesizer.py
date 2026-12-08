"""Deterministic five-stage board synthesis and LCEDA/JLC export bundle."""

from __future__ import annotations

import csv
import io
import json
import math
import re
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .catalog import PARTS_BY_LCSC, PartSpec
from .solver import (
    BasicPartsSolver, BoardDesignRequest, SafetyConstraintError, SolverChoice,
)

ExporterCallback = Callable[["SynthesizedDesign", Path], dict[str, Path] | None]
LOCKED_NETS = ["GND", "VBUS_5V", "VCC_3V3", "USB_CC1", "USB_CC2", "NRST"]

# Conservative body/courtyard envelopes used only for placement clearance.
_COURTYARD_SIZES_MM = {
    "USB_Type-C_16P": (10.0, 7.6), "SOT-23-6": (4.0, 3.0),
    "SOD-123": (4.0, 3.0), "SOT-223": (6.0, 7.0),
    "SOT-23-5": (4.0, 3.0), "SOT-23-3": (3.5, 3.0),
    "SOIC-8": (6.0, 6.0), "4.0x4.0mm": (5.0, 5.0),
    "LQFP-48": (9.0, 9.0), "QFN-32": (5.0, 5.0),
    "DFN-8": (4.0, 4.0), "HDR-1x4-2.54mm": (12.0, 5.0),
    "SOT-23-8": (4.0, 3.0), "0603": (1.6, 0.8),
    "0805": (2.0, 1.25), "HC-49S-SMD": (6.0, 4.0),
}
_PLACEMENT_CLEARANCE_MM = 0.5


@dataclass
class ModuleContract:
    module_id: str
    title: str
    function: str
    refdes: list[str] = field(default_factory=list)
    locked_nets: list[str] = field(default_factory=list)
    constraints: dict[str, object] = field(default_factory=dict)


@dataclass
class PlacementRegion:
    module_id: str
    x_mm: float
    y_mm: float
    width_mm: float
    height_mm: float
    side: str = "top"


@dataclass
class PlacementContract:
    board_width_mm: float
    board_height_mm: float
    regions: list[PlacementRegion] = field(default_factory=list)
    placements: list[dict[str, object]] = field(default_factory=list)
    decoupling_constraints: list[dict[str, object]] = field(default_factory=list)


@dataclass
class SynthesizedDesign:
    request: BoardDesignRequest
    modules: list[ModuleContract]
    placement_contract: PlacementContract
    circuit_ir: dict[str, object]
    bom: list[dict[str, object]]
    choices: list[SolverChoice] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class LiveEdaVerificationResult:
    passed: bool
    delivered: bool
    status: str
    error_code: str | None
    reasons: list[str]
    checks: dict[str, bool]
    bom_summary: dict[str, Any]
    netlist_summary: dict[str, Any]
    bom_metrics: dict[str, Any] = field(default_factory=dict)
    pcb_metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class BoardSynthesizer:
    def __init__(self) -> None:
        self.solver = BasicPartsSolver()
        self._active_modules: list[ModuleContract] = []
        self._parts: dict[str, PartSpec] = {}
        self._positions: dict[str, tuple[float, float]] = {}
        self._net_pads: dict[str, set[tuple[str, str]]] = {}

    def synthesize(self, req: BoardDesignRequest) -> SynthesizedDesign:
        self.solver.validate_request(req)
        self._active_request = req
        self._parts, self._positions, self._net_pads = {}, {}, {}
        mcu_name = self.solver.normalize_mcu(req.mcu)
        modules = [
            ModuleContract("M1_TYPEC_POWER_ESD", "USB Type-C power and ESD",
                           "5 V input, independent 5.1 k CC sinks and USB ESD protection",
                           locked_nets=["GND", "VBUS_5V", "USB_CC1", "USB_CC2"]),
            ModuleContract("M2_POWER_3V3", "Regulated 3.3 V rail",
                           f"{req.power_topology} conversion from VBUS_5V to VCC_3V3",
                           locked_nets=["GND", "VBUS_5V", "VCC_3V3"]),
            ModuleContract("M3_MCU_MINIMAL", "MCU minimum system",
                           "Approved MCU, reset pull-up, SWD and crystal where supported",
                           locked_nets=["GND", "VCC_3V3", "NRST"]),
            ModuleContract("M4_INTERFACES", "Low-speed interfaces",
                           ", ".join(req.interfaces) or "no external interfaces"),
            ModuleContract("M5_DECOUPLING", "Local power decoupling",
                           "One 100 nF MLCC per IC supply pin within 3 mm",
                           locked_nets=["GND", "VCC_3V3"]),
        ]
        self._active_modules = modules
        placement = PlacementContract(req.board_width_mm, req.board_height_mm)
        width, height = req.board_width_mm, req.board_height_mm
        # Keep connectors and the MCU in separate routing bands. Decoupling
        # uses the opposite side underneath its target supply pins.
        m1_height = height * 0.22
        # Smaller boards still need room for the regulator and MCU courtyards.
        m2_height = max(height * 0.16, 7.0)
        m3_height = max(height * 0.22, 9.0)
        m4_height = height - m1_height - m2_height - m3_height
        placement.regions = [
            PlacementRegion(modules[0].module_id, 0.0, 0.0, width * 0.40, m1_height),
            PlacementRegion(modules[1].module_id, width * 0.40, 0.0, width * 0.60, m2_height),
            PlacementRegion(modules[2].module_id, width * 0.40, m2_height,
                            width * 0.60, m3_height),
            PlacementRegion(modules[3].module_id, 0.0, m1_height,
                            width * 0.40, m4_height),
            PlacementRegion(modules[4].module_id, 0.0, 0.0, width, height, side="bottom"),
        ]

        choices: list[SolverChoice] = []
        choices.extend(self._module_typec(modules[0]))
        choices.extend(self._module_power(modules[1], req))
        choices.extend(self._module_mcu(modules[2], req, mcu_name))
        choices.extend(self._module_interfaces(modules[3], req))
        choices.extend(self._module_decoupling(modules[4]))

        self._place_top_level(placement)
        self._place_decoupling(placement)
        self._validate_placement(placement)
        for refdes in sorted(self._positions):
            x, yy = self._positions[refdes]
            module_id = next(m.module_id for m in modules if refdes in m.refdes)
            placement.placements.append({
                "refdes": refdes, "x_mm": round(x, 3), "y_mm": round(yy, 3),
                "rotation_deg": 0.0,
                "side": "bottom" if refdes.startswith("C_DEC_") else "top",
                "region_id": module_id,
            })

        self._connect_all_unassigned()
        components = []
        for refdes in sorted(self._parts):
            part = self._parts[refdes]
            components.append({
                "refdes": refdes, "lcsc_part": part.lcsc_part, "mpn": part.mpn,
                "category": part.category, "package": part.package,
                "value": part.value, "part_tier": part.part_tier,
                "pinout": dict(part.pinout),
            })
        pin_connections = [
            {"refdes": refdes, "pad_number": pad, "net": net}
            for net in sorted(self._net_pads)
            for refdes, pad in sorted(self._net_pads[net])
        ]
        nets = [
            {"name": net, "pins": [
                {"refdes": refdes, "pad_number": pad}
                for refdes, pad in sorted(pads)
            ]}
            for net, pads in sorted(self._net_pads.items())
        ]
        power_choice = next(c.part for c in choices if c.part.category in {"ldo", "sync_buck"})
        envelope = {
            "vin_v": req.vin_v, "vout_v": req.vout_v,
            "max_load_a": req.max_load_a, "ambient_temp_c": req.ambient_temp_c,
            "mcu": mcu_name, "power_topology": req.power_topology,
            "interfaces": list(req.interfaces), "regulator_mpn": power_choice.mpn,
        }
        circuit_ir: dict[str, object] = {
            "schema_version": "1.0", "project_name": req.project_name,
            "components": components, "nets": nets, "pin_connections": pin_connections,
            "locked_nets": list(LOCKED_NETS), "operating_envelope": envelope,
            "evidence_records": [
                {"lcsc_part": p.lcsc_part, "mpn": p.mpn, **p.evidence}
                for p in sorted(self._parts.values(), key=lambda p: p.lcsc_part)
            ],
            "modules": [
                {"module_id": m.module_id, "title": m.title, "function": m.function,
                 "refdes": m.refdes, "locked_nets": m.locked_nets, "constraints": m.constraints}
                for m in modules
            ],
            "placement_contract": _placement_dict(placement),
        }
        bom = [{
            "refdes": refdes, "lcsc_part": part.lcsc_part, "mpn": part.mpn,
            "description": f"{part.category} {part.value or ''}".strip(),
            "package": part.package, "value": part.value or "",
            "quantity": 1, "part_tier": part.part_tier,
            "unit_price_usd": part.unit_price_usd, "feeder_fee_usd": part.feeder_fee_usd,
        } for refdes, part in sorted(self._parts.items())]
        notes = [
            "Catalog prices/tiers are snapshots; refresh before assembly.",
            "Pin maps use logical pad aliases; verify package footprint against the datasheet.",
            "Gerber/drill and eprj3 files are placeholders until eda_exporter is attached.",
            "Buck design requires switching-layout, feedback-divider and compensation review before fabrication.",
        ]
        design = SynthesizedDesign(req, modules, placement, circuit_ir, bom, choices, notes)
        return design

    def _choice(self, category: str, req: BoardDesignRequest, *, current: float = 0.0,
                vin: float | None = None, lcsc: str | None = None) -> SolverChoice:
        choice = self.solver.select_part(
            category,  # type: ignore[arg-type]
            vin_v=req.vout_v if vin is None else vin, vout_v=req.vout_v,
            required_current_a=current, ambient_temp_c=req.ambient_temp_c,
            prefer_basic=req.prefer_basic_parts,
            require_guaranteed=req.require_guaranteed_evidence,
        )
        if lcsc:
            fixed = PARTS_BY_LCSC[lcsc]
            if fixed.category != category:
                raise SafetyConstraintError(f"{lcsc} is not a {category} part")
            if fixed.temp_min_c > req.ambient_temp_c or fixed.temp_max_c < req.ambient_temp_c:
                raise SafetyConstraintError(f"{fixed.mpn} is outside its temperature range")
            choice = SolverChoice(fixed, f"fixed-function {fixed.mpn}", choice.electrical_checks, 0.0)
        return choice

    def _add(self, refdes: str, category: str, req: BoardDesignRequest, *,
             value: str | None = None, current: float = 0.0, vin: float | None = None,
             lcsc: str | None = None) -> PartSpec:
        rail_v = req.vout_v if vin is None else vin
        choice = self._choice(category, req, current=current, vin=vin, lcsc=lcsc)
        if value is not None:
            candidates = [
                p for p in PARTS_BY_LCSC.values()
                if p.category == category and p.value == value
                and (not req.require_guaranteed_evidence or p.guarantee_class == "GUARANTEED")
                and p.temp_min_c <= req.ambient_temp_c <= p.temp_max_c
                and (p.voltage_rating_v >= rail_v if category == "capacitor" else True)
            ]
            if not candidates:
                raise SafetyConstraintError(f"no safe {category} with value {value}")
            selected = min(candidates, key=lambda p: (p.part_tier != "BASIC", p.unit_price_usd + p.feeder_fee_usd))
            choice = SolverChoice(selected, f"exact value {value}", choice.electrical_checks, 0.0)
        self._parts[refdes] = choice.part
        return choice.part

    def _connect(self, refdes: str, pad: str, net: str) -> None:
        self._net_pads.setdefault(net, set()).add((refdes, pad))

    def _connect_part(self, refdes: str, mapping: dict[str, str]) -> None:
        for pad, net in mapping.items():
            self._connect(refdes, pad, net)

    def _connect_all_unassigned(self) -> None:
        for refdes, part in self._parts.items():
            for pad in part.pinout:
                if not any((refdes, pad) in pads for pads in self._net_pads.values()):
                    self._connect(refdes, pad, f"NC_{refdes}_{pad}")

    def _module_typec(self, module: ModuleContract) -> list[SolverChoice]:
        req = self._request
        self._add("J1", "usb_c", req, lcsc="C165948")
        self._add("U1_ESD", "esd", req, lcsc="C7519")
        self._add("D1", "diode", req, lcsc="C2943878")
        self._add("R_CC1", "resistor", req, value="5.1k")
        self._add("R_CC2", "resistor", req, value="5.1k")
        self._connect_part("J1", {
            "A1B12": "GND", "B1A12": "GND",
            "A4B9": "VBUS_5V", "B4A9": "VBUS_5V",
            "A5": "USB_CC1", "B5": "USB_CC2",
            "A6": "USB_DP", "B6": "USB_DP", "A7": "USB_DM", "B7": "USB_DM",

        })
        self._connect_part("U1_ESD", {"1": "USB_DM", "2": "GND", "3": "USB_DP",
                                      "4": "USB_DP", "5": "GND", "6": "USB_DM"})
        # Series input Schottky, cathode toward the regulator rail.
        self._connect_part("D1", {"2": "VBUS_5V", "1": "VIN_PROTECTED"})
        for cc, resistor in (("USB_CC1", "R_CC1"), ("USB_CC2", "R_CC2")):
            self._connect_part(resistor, {"1": cc, "2": "GND"})
        module.refdes = ["J1", "U1_ESD", "D1", "R_CC1", "R_CC2"]
        module.constraints = {"cc_resistance_ohm": 5100, "cc_nets_isolated": True}
        return []

    def _module_power(self, module: ModuleContract, req: BoardDesignRequest) -> list[SolverChoice]:
        selected = self._add("U2_REG", req.power_topology, req,
                             current=req.max_load_a, vin=req.vin_v)
        self._add("C_IN", "capacitor", req, value="10uF", vin=req.vin_v)
        self._add("C_OUT", "capacitor", req, value="10uF")
        module.refdes = ["U2_REG", "C_IN", "C_OUT"]
        if req.power_topology == "sync_buck":
            self._add("L1", "inductor", req, value="4.7uH", current=req.max_load_a, vin=req.vin_v)
            self._add("R_FB_TOP", "resistor", req, value="10k")
            self._add("R_FB_BOT", "resistor", req, value="1k")
            module.refdes.extend(["L1", "R_FB_TOP", "R_FB_BOT"])
        if selected.category == "ldo":
            roles = selected.pinout
            vin_pin = next(p for p, r in roles.items() if r == "VIN")
            vout_pads = [p for p, r in roles.items() if r.startswith("VOUT")]
            self._connect("U2_REG", vin_pin, "VIN_PROTECTED")
            for pad in vout_pads:
                self._connect("U2_REG", pad, "VCC_3V3")
            for pad, role in roles.items():
                if role.startswith("GND") or role == "VSS":
                    self._connect("U2_REG", pad, "GND")
                elif role in {"EN", "CE"}:
                    self._connect("U2_REG", pad, "VIN_PROTECTED")
            self._connect_part("C_IN", {"1": "VIN_PROTECTED", "2": "GND"})
            self._connect_part("C_OUT", {"1": "VCC_3V3", "2": "GND"})
        else:
            for pad, role in selected.pinout.items():
                net = {
                    "VIN": "VIN_PROTECTED", "GND": "GND", "VOUT": "VCC_3V3",
                    "EN": "VIN_PROTECTED", "BST": "SW_NODE", "PH": "SW_NODE",
                    "SS": "VCC_3V3", "PG": "VCC_3V3",
                }.get(role, "NC")
                # FB divider is illustrative until the selected IC's reference
                # voltage and resistor recommendations are checked.
                self._connect("U2_REG", pad, "VFB" if role == "FB" else net)
            self._connect_part("C_IN", {"1": "VIN_PROTECTED", "2": "GND"})
            self._connect_part("C_OUT", {"1": "VCC_3V3", "2": "GND"})
            self._connect_part("L1", {"1": "SW_NODE", "2": "VCC_3V3"})
            self._connect_part("R_FB_TOP", {"1": "VCC_3V3", "2": "VFB"})
            self._connect_part("R_FB_BOT", {"1": "VFB", "2": "GND"})
            module.constraints["requires_feedback_divider_and_compensation_review"] = True
        module.constraints["regulator_mpn"] = selected.mpn
        return [SolverChoice(selected, "selected regulated power stage", {}, 0.0)]

    def _module_mcu(self, module: ModuleContract, req: BoardDesignRequest, mcu_name: str) -> list[SolverChoice]:
        selected = next((
            p for p in PARTS_BY_LCSC.values()
            if p.category == "mcu" and p.mpn == mcu_name
            and (not req.require_guaranteed_evidence or p.guarantee_class == "GUARANTEED")
            and p.temp_min_c <= req.ambient_temp_c <= p.temp_max_c
        ), None)
        if selected is None:
            raise SafetyConstraintError(
                f"no safe mcu part {mcu_name} satisfies the requested evidence and temperature range"
            )
        self._parts["U3_MCU"] = selected
        self._add("R_NRST", "resistor", req, value="10k")
        self._add("J_SWD", "header", req, lcsc="C54620387")
        module.refdes = ["U3_MCU", "R_NRST", "J_SWD"]
        if mcu_name != "ESP32-C3FN4":
            self._add("Y1", "crystal", req, value="8MHz")
            self._add("C_X1", "capacitor", req, value="22pF")
            self._add("C_X2", "capacitor", req, value="22pF")
            module.refdes.extend(["Y1", "C_X1", "C_X2"])
            self._connect_part("Y1", {"1": "XTAL_1", "2": "XTAL_2"})
            self._connect_part("C_X1", {"1": "XTAL_1", "2": "GND"})
            self._connect_part("C_X2", {"1": "XTAL_2", "2": "GND"})
        role_nets = {
            "OSC_IN/PD0": "XTAL_1", "OSC_OUT/PD1": "XTAL_2",
            "PA9": "UART1_TX", "PA10": "UART1_RX",
            "PA11/USB1DM": "USB_DM", "PA12/USB1DP": "USB_DP",
            "PA13/SWDIO": "SWDIO", "PA14/SWCLK": "SWCLK",
            "PB6": "I2C1_SCL", "PB7": "I2C1_SDA",
            "PA2/ADC2": "RS485_TX", "PA3/ADC3": "RS485_RX",
            "PA4/ADC4/DAC0": "RS485_DE", "BOOT0": "GND",
            "VBAT": "VCC_3V3", "VSSA": "GND",
            "VDD_VIO_1": "VCC_3V3", "VDD_2": "VCC_3V3", "VDD_VIO_3": "VCC_3V3",
            "VDDA": "VCC_3V3", "VSS_1": "GND", "VSS_2": "GND", "VSS_3": "GND",
        }
        for pad, role in selected.pinout.items():
            if role.startswith("VSS") or role == "GND":
                net = "GND"
            elif role.startswith("VDD") or role in {"VDDA", "3V3", "0VDD"}:
                net = "VCC_3V3"
            else:
                net = role_nets.get(role, role)
            self._connect("U3_MCU", pad, net)
        self._connect_part("R_NRST", {"1": "VCC_3V3", "2": "NRST"})
        if mcu_name == "ESP32-C3FN4":
            self._connect_part("J_SWD", {"1": "IO2", "2": "GND", "3": "IO3", "4": "EN"})
            module.constraints["debug_note"] = "USB boot loader; header aliases IO2/IO3/EN"
        else:
            self._connect_part("J_SWD", {"1": "SWDIO", "2": "GND", "3": "SWCLK", "4": "NRST"})
        return [SolverChoice(selected, "approved MCU", {}, 0.0)]

    def _module_interfaces(self, module: ModuleContract, req: BoardDesignRequest) -> list[SolverChoice]:
        choices: list[SolverChoice] = []
        if "i2c" in req.interfaces:
            self._add("U4_SENS", "sensor_i2c", req, lcsc="C77361")
            self._add("R_SCL", "resistor", req, value="4.7k")
            self._add("R_SDA", "resistor", req, value="4.7k")
            self._add("C_SENS", "capacitor", req, value="100nF")
            module.refdes.extend(["U4_SENS", "R_SCL", "R_SDA", "C_SENS"])
            self._connect_part("U4_SENS", {
                "1": "I2C1_SDA", "2": "GND", "3": "I2C_ALERT", "4": "I2C1_SCL",
                "5": "VCC_3V3", "6": "VCC_3V3", "7": "GND", "8": "GND", "9": "GND",
            })
            self._connect_part("R_SCL", {"1": "VCC_3V3", "2": "I2C1_SCL"})
            self._connect_part("R_SDA", {"1": "VCC_3V3", "2": "I2C1_SDA"})
            self._connect_part("C_SENS", {"1": "VCC_3V3", "2": "GND"})
        if "uart" in req.interfaces:
            self._add("J_UART", "uart_iface", req, lcsc="C2718488")
            self._add("R_TX", "resistor", req, value="33")
            self._add("R_RX", "resistor", req, value="33")
            module.refdes.extend(["J_UART", "R_TX", "R_RX"])
            self._connect_part("J_UART", {"1": "UART_TX", "2": "UART_RX", "3": "GND", "4": "VCC_3V3"})
            self._connect_part("R_TX", {"1": "UART1_TX", "2": "UART_TX"})
            self._connect_part("R_RX", {"1": "UART_RX", "2": "UART1_RX"})
        if "rs485" in req.interfaces:
            self._add("U5_485", "rs485_trx", req, lcsc="C8963")
            self._add("R_TERM", "resistor", req, value="120")
            self._add("D_485", "rs485_trx", req, lcsc="C83420")
            self._add("C_485", "capacitor", req, value="100nF")
            module.refdes.extend(["U5_485", "R_TERM", "D_485", "C_485"])
            self._connect_part("U5_485", {
                "1": "RS485_RX", "2": "GND", "3": "RS485_DE", "4": "RS485_TX",
                "5": "GND", "6": "RS485_A", "7": "RS485_B", "8": "VCC_3V3",
            })
            self._connect_part("R_TERM", {"1": "RS485_A", "2": "RS485_B"})
            self._connect_part("D_485", {"1": "RS485_A", "2": "GND", "3": "RS485_B"})
            self._connect_part("C_485", {"1": "VCC_3V3", "2": "GND"})
        return choices

    def _module_decoupling(self, module: ModuleContract) -> list[SolverChoice]:
        req = self._request
        targets = [
            (refdes, pad, role)
            for refdes, part in sorted(self._parts.items())
            for pad, role in sorted(part.pinout.items())
            if refdes.startswith("U")
            and (role.startswith("VDD") or role in {"VDDA", "VCC", "3V3"})
        ]
        for index, (target, pad, _role) in enumerate(targets, 1):
            refdes = f"C_DEC_{index:02d}"
            self._add(refdes, "capacitor", req, value="100nF")
            self._connect_part(refdes, {"1": "VCC_3V3", "2": "GND"})
            module.refdes.append(refdes)
        module.constraints.update({"max_distance_mm": 3.0, "targets": [
            {"target_refdes": ref, "target_pad": pad} for ref, pad, _ in targets
        ]})
        return []

    def _place_top_level(self, placement: PlacementContract) -> None:
        # Normalized anchors leave routing channels between all large parts
        # instead of packing courtyard envelopes onto a 2 mm grid.
        cc_resistor_y = max(0.19666666666666666, 8.1 / placement.board_height_mm)
        anchors = {
            "J1": (0.10, max(0.06333333333333334, 3.8 / placement.board_height_mm)),
            "U1_ESD": (0.25, 0.14166666666666666), "D1": (0.35, 0.14166666666666666),
            "R_CC1": (0.25, cc_resistor_y), "R_CC2": (0.35, cc_resistor_y),
            "U2_REG": (0.48, 0.50), "C_IN": (0.60, 0.20), "C_OUT": (0.60, 0.80),
            "L1": (0.72, 0.50), "R_FB_TOP": (0.84, 0.50), "R_FB_BOT": (0.92, 0.50),
            "U3_MCU": (0.76, 0.50), "R_NRST": (0.62, 0.25), "J_SWD": (0.52, 0.72),
            "Y1": (0.92, 0.25), "C_X1": (0.90, 0.80), "C_X2": (0.98, 0.80),
            "U4_SENS": (0.20, 0.20), "R_SCL": (0.04, 0.10), "R_SDA": (0.04, 0.30),
            "C_SENS": (0.20, 0.50), "J_UART": (0.12, 0.80),
            "R_TX": (0.04, 0.50), "R_RX": (0.28, 0.90),
            "U5_485": (0.32, 0.22), "R_TERM": (0.32, 0.50),
            "D_485": (0.32, 0.68), "C_485": (0.36, 0.86),
        }
        for module in self._modules[:4]:
            region = next(r for r in placement.regions if r.module_id == module.module_id)
            for refdes in module.refdes:
                x, y = anchors[refdes]
                self._positions[refdes] = (
                    x * placement.board_width_mm,
                    y * placement.board_height_mm if module is self._modules[0]
                    else region.y_mm + y * region.height_mm,
                )

    def _place_decoupling(self, placement: PlacementContract) -> None:
        targets = self._modules[4].constraints["targets"]
        grouped: dict[str, list[dict[str, object]]] = {}
        for target in targets:
            grouped.setdefault(str(target["target_refdes"]), []).append(target)
        # Bottom-side placement keeps the 9 x 9 mm MCU courtyard clear while
        # putting every capacitor within 3 mm of its target center.
        index = 0
        for target_ref, target_pads in grouped.items():
            quadrants = [(-2.0, -2.0), (2.0, -2.0),
                         (-2.0, 2.0), (2.0, 2.0)]
            extra_slots = [(0.0, 2.8), (0.0, -2.8), (2.8, 0.0), (-2.8, 0.0)]
            slots = quadrants.copy()
            for dx, dy in extra_slots:
                if all(abs(dx - sx) >= 2.1 or abs(dy - sy) >= 1.3
                       for sx, sy in slots):
                    slots.append((dx, dy))
            tx, ty = self._positions[target_ref]
            offsets = [(0.0, 0.0)] if len(target_pads) == 1 else slots
            if len(target_pads) > len(offsets):
                raise SafetyConstraintError(f"too many supply pins to decouple {target_ref}")
            for target, (dx, dy) in zip(target_pads, offsets):
                index += 1
                refdes = f"C_DEC_{index:02d}"
                cx, cy = tx + dx, ty + dy
                distance = math.hypot(cx - tx, cy - ty)
                if distance > 3.0 + 1e-9:
                    raise SafetyConstraintError(f"{refdes} cannot meet the 3 mm decoupling rule")
                self._positions[refdes] = (cx, cy)
                placement.decoupling_constraints.append({
                    "capacitor": refdes, "target_refdes": target_ref,
                    "target_pad": target["target_pad"], "distance_mm": round(distance, 3),
                    "max_distance_mm": 3.0, "passed": True,
                })

    def _validate_placement(self, placement: PlacementContract) -> None:
        regions = {region.module_id: region for region in placement.regions}
        envelopes = {}
        for refdes, (x, y) in self._positions.items():
            width, height = _COURTYARD_SIZES_MM[self._parts[refdes].package]
            side = "bottom" if refdes.startswith("C_DEC_") else "top"
            envelopes[refdes] = (x, y, width, height, side)
            region = regions[next(
                module.module_id for module in self._modules if refdes in module.refdes
            )]
            if (x - width / 2 < -1e-9 or y - height / 2 < -1e-9
                    or x + width / 2 > placement.board_width_mm + 1e-9
                    or y + height / 2 > placement.board_height_mm + 1e-9
                    or x - width / 2 < region.x_mm - 1e-9
                    or y - height / 2 < region.y_mm - 1e-9
                    or x + width / 2 > region.x_mm + region.width_mm + 1e-9
                    or y + height / 2 > region.y_mm + region.height_mm + 1e-9):
                raise SafetyConstraintError(
                    f"board is too small for the courtyard clearance of {refdes}"
                )
        refs = sorted(envelopes)
        for index, first in enumerate(refs):
            x1, y1, w1, h1, side1 = envelopes[first]
            for second in refs[index + 1:]:
                x2, y2, w2, h2, side2 = envelopes[second]
                if side1 != side2:
                    continue
                gap_x = abs(x1 - x2) - (w1 + w2) / 2
                gap_y = abs(y1 - y2) - (h1 + h2) / 2
                if (gap_x < _PLACEMENT_CLEARANCE_MM - 1e-9
                        and gap_y < _PLACEMENT_CLEARANCE_MM - 1e-9):
                    raise SafetyConstraintError(
                        f"courtyard clearance between {first} and {second} is below "
                        f"{_PLACEMENT_CLEARANCE_MM:g} mm; increase the board size"
                    )

    @property
    def _request(self) -> BoardDesignRequest:
        if not hasattr(self, "_active_request"):
            raise RuntimeError("synthesize() must be called first")
        return self._active_request

    @property
    def _modules(self) -> list[ModuleContract]:
        return self._active_modules


def _placement_dict(placement: PlacementContract) -> dict[str, object]:
    return {
        "board_width_mm": placement.board_width_mm,
        "board_height_mm": placement.board_height_mm,
        "regions": [
            {"module_id": r.module_id, "x_mm": r.x_mm, "y_mm": r.y_mm,
             "width_mm": r.width_mm, "height_mm": r.height_mm, "side": r.side}
            for r in placement.regions
        ],
        "placements": placement.placements,
        "decoupling_constraints": placement.decoupling_constraints,
    }


def _write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def export_bundle(
    design: SynthesizedDesign, output_dir: Path,
    *, eda_exporter: ExporterCallback | None = None,
) -> dict[str, Path]:
    """Write deterministic IR/CPL/BOM files and optional real EDA artifacts.

    ``eda_exporter(design, output_dir)`` may return a mapping of additional
    artifact paths (e.g. real Gerbers/drill files) or ``None``.  The hook is
    called only after the JSON/CSV metadata has been written.
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "circuit_ir": output_dir / "circuit_ir.json",
        "placement_contract": output_dir / "placement_contract.json",
        "bom": output_dir / "bom_jlcpcb.csv",
        "cpl": output_dir / "cpl_jlcpcb.csv",
        "project_manifest": output_dir / "project_manifest.eprj3.json",
        "export_summary": output_dir / "fabrication_export_summary.json",
    }
    _write_json(paths["circuit_ir"], design.circuit_ir)
    _write_json(paths["placement_contract"], _placement_dict(design.placement_contract))
    buffer = io.StringIO(newline="")
    fields = ["refdes", "quantity", "lcsc_part", "mpn", "description", "package",
              "value", "part_tier", "unit_price_usd", "feeder_fee_usd"]
    writer = csv.DictWriter(buffer, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(design.bom)
    paths["bom"].write_text(buffer.getvalue(), encoding="utf-8")
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["refdes", "mid_x_mm", "mid_y_mm", "rotation_deg", "side", "package"])
    packages = {c["refdes"]: c["package"] for c in design.circuit_ir["components"]}  # type: ignore[index]
    for p in design.placement_contract.placements:
        writer.writerow([p["refdes"], p["x_mm"], p["y_mm"], p["rotation_deg"],
                         p["side"], packages[str(p["refdes"])]])
    paths["cpl"].write_text(buffer.getvalue(), encoding="utf-8")
    _write_json(paths["project_manifest"], {
        "format": "circuitguard-lceda-pro-manifest", "schema_version": "1.0",
        "project_name": design.request.project_name,
        "status": "metadata_only" if eda_exporter is None else "delegated",
        "delivered": False,
        "circuit_ir": paths["circuit_ir"].name,
        "placement_contract": paths["placement_contract"].name,
        "bom": paths["bom"].name, "cpl": paths["cpl"].name,
        "board_mm": [design.request.board_width_mm, design.request.board_height_mm],
        "notes": design.notes,
    })
    _write_json(paths["export_summary"], {
        "status": "metadata_only", "delivered": False,
        "component_count": len(design.bom),
        "gerber_files": [], "drill_files": [],
        "note": "Attach eda_exporter for real LCEDA Pro .eprj3 and fabrication outputs.",
    })
    if eda_exporter is not None:
        extra = eda_exporter(design, output_dir) or {}
        paths.update({key: Path(path) for key, path in extra.items()})
    return paths


def _alnum_upper(value: object) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _row_text(row: dict[str, Any], *names: str) -> str:
    normalized = {_alnum_upper(key): value for key, value in row.items()}
    for name in names:
        value = normalized.get(_alnum_upper(name))
        if value is not None:
            return str(value).strip()
    return ""


def _report_path(value: object, report_path: Path | None, output_dir: Path | None) -> Path:
    path = Path(str(value))
    if path.is_absolute():
        return path
    base = output_dir or (report_path.parent if report_path else Path.cwd())
    return base / path


def _csv_rows(path: Path) -> list[list[str]]:
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8-sig")
    if not text.strip():
        return []
    try:
        delimiter = csv.Sniffer().sniff(text[:8192], delimiters=",\t").delimiter
    except csv.Error:
        first_line = next((line for line in text.splitlines() if line.strip()), "")
        delimiter = "\t" if first_line.count("\t") > first_line.count(",") else ","
    return [row for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
            if any(cell.strip() for cell in row)]


def _bom_rows_from_csv(path: Path) -> list[dict[str, str]]:
    rows = _csv_rows(path)
    if not rows:
        return []
    headers = [_alnum_upper(name) for name in rows[0]]
    aliases = {
        "refdes": ("REFDES", "DESIGNATOR", "DESIGNATORS", "REFERENCE", "REFERENCES"),
        "mpn": ("MPN", "MANUFACTURERPART", "MANUFACTURERPARTNUMBER"),
        "lcsc_part": ("LCSCPART", "LCSCPARTNUMBER", "SUPPLIERPART"),
        "value": ("VALUE", "COMMENT"),
        "description": ("DESCRIPTION",),
    }
    columns = {}
    for field_name, names in aliases.items():
        columns[field_name] = next((headers.index(name) for name in names if name in headers), None)
    result = []
    for values in rows[1:]:
        row = {
            field_name: (values[index].strip() if index is not None and index < len(values) else "")
            for field_name, index in columns.items()
        }
        for refdes in re.split(r"[,;\s]+", row["refdes"]):
            if refdes:
                result.append({**row, "refdes": refdes})
    return result


def _passive_mpn_matches(expected: dict[str, Any], exported: dict[str, Any]) -> bool:
    expected_mpn = _alnum_upper(expected.get("mpn"))
    exported_mpn = _alnum_upper(exported.get("mpn"))
    if expected_mpn and expected_mpn == exported_mpn:
        return True

    def core(row: dict[str, Any], mpn: str) -> str:
        for package in (_alnum_upper(row.get("package")), _alnum_upper(row.get("footprint"))):
            if len(package) >= 3 and mpn.endswith(package):
                mpn = mpn[:-len(package)]
                break
        return re.sub(r"(?:TR|TAPE|REEL|8D|7D|13D)$", "", mpn)

    return bool(expected_mpn and exported_mpn
                and core(expected, expected_mpn) == core(exported, exported_mpn))


def _bom_identity_matches(expected: dict[str, Any], exported: dict[str, Any]) -> bool:
    if _alnum_upper(expected.get("mpn")) == _alnum_upper(exported.get("mpn")) and expected.get("mpn"):
        return True
    if (_alnum_upper(expected.get("lcsc_part")) == _alnum_upper(exported.get("lcsc_part"))
            and expected.get("lcsc_part")):
        return True
    refdes = str(expected.get("refdes", "")).upper()
    expected_mpn = _alnum_upper(expected.get("mpn"))
    exported_mpn = _alnum_upper(exported.get("mpn"))
    if (expected_mpn.startswith("SHT30DISB") and exported_mpn.startswith(expected_mpn)
            and (not expected.get("lcsc_part") or not exported.get("lcsc_part")
                 or _alnum_upper(expected.get("lcsc_part")) == _alnum_upper(exported.get("lcsc_part")))):
        return True
    if refdes in {"J_SWD", "J_UART"}:
        header_text = " ".join(str(exported.get(key, "")) for key in
                               ("value", "mpn", "description", "package", "footprint")).upper()
        return "2.54" in header_text
    if refdes.startswith(("R", "C", "L")) and _passive_mpn_matches(expected, exported):
        return _alnum_upper(expected.get("value")) == _alnum_upper(exported.get("value"))
    return False


def _normalized_net_pads(rows: object) -> dict[str, set[tuple[str, str]]]:
    grouped: dict[str, set[tuple[str, str]]] = {}
    if not isinstance(rows, list):
        return grouped
    for row in rows:
        if not isinstance(row, dict):
            continue
        refdes = _row_text(row, "refdes", "designator")
        pad = _row_text(row, "pad_number", "pad", "pin").upper()
        net = _row_text(row, "net", "net_name")
        if refdes and pad and net:
            grouped.setdefault(net, set()).add((refdes.upper(), pad))
    return grouped


def compute_bom_cost_metrics(bom: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize Basic/SMD placement counts and Extended-part setup fees."""

    total_basic = 0
    total_count = 0
    smd_basic = 0
    smd_count = 0
    extended_mpns: set[str] = set()
    tht_categories = {"HEADER", "UART_IFACE"}
    tht_indicators = ("HDR-TH", "2.54MM HEADER", "HDR-1X4", "DIP", "THROUGH")
    for row in bom:
        part = PARTS_BY_LCSC.get(str(row.get("lcsc_part", "")))
        tier = str(row.get("part_tier") or (part.part_tier if part else "EXTENDED")).upper()
        category = str(row.get("category") or (part.category if part else "")).upper()
        package = str(row.get("package") or (part.package if part else "")).upper()
        description = str(row.get("description", "")).upper()
        mpn = str(row.get("mpn") or (part.mpn if part else "")).upper()
        text = " ".join((package, description, mpn))
        is_smd = category not in tht_categories and not (
            "SMD" not in text and any(token in text for token in tht_indicators)
        )
        quantity = max(0, int(row.get("quantity", 1)))
        total_count += quantity
        is_basic = tier == "BASIC"
        if is_basic:
            total_basic += quantity
        if is_smd:
            smd_count += quantity
            if is_basic:
                smd_basic += quantity
        if not is_basic:
            extended_mpns.add(str(row.get("mpn") or row.get("lcsc_part")
                                  or (part.mpn if part else "")))
    return {
        "total_basic_part_count": total_basic,
        "total_part_count": total_count,
        "total_basic_part_ratio": round(total_basic / total_count, 4) if total_count else 0.0,
        "smd_basic_part_count": smd_basic,
        "smd_part_count": smd_count,
        "smd_basic_part_ratio": round(smd_basic / smd_count, 4) if smd_count else 0.0,
        "unique_extended_mpn_count": len(extended_mpns),
        "estimated_smt_setup_fee_usd": round(len(extended_mpns) * 3.0, 2),
        "fee_model_version": "jlcpcb_ext_mpn_v1",
    }


def verify_live_eda_delivery(
    design: SynthesizedDesign,
    report: dict[str, Any] | str | Path,
    *,
    output_dir: Path | None = None,
    require_pcb_metrics: bool = False,
) -> LiveEdaVerificationResult:
    """Verify physical artifacts, DRC/reopen evidence, and design semantics."""

    report_path = Path(report) if isinstance(report, (str, Path)) else None
    reasons: list[str] = []
    try:
        data = json.loads(report_path.read_text(encoding="utf-8")) if report_path else report
        if not isinstance(data, dict):
            raise ValueError("live export report must be a JSON object")
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        data = {}
        reasons.append(f"live export report is unreadable: {exc}")
    report_data: dict[str, Any] = data

    artifact_errors: list[str] = []
    for key in ("eprj3_path", "gerber_path", "bom_path", "cpl_path"):
        value = report_data.get(key)
        if not value:
            artifact_errors.append(f"{key} is missing")
            continue
        path = _report_path(value, report_path, output_dir)
        try:
            if not path.is_file() or path.stat().st_size <= 0:
                artifact_errors.append(f"{key} is missing or empty: {path}")
                continue
            if key == "gerber_path" and path.suffix.lower() == ".zip":
                with zipfile.ZipFile(path) as archive:
                    if not archive.namelist():
                        artifact_errors.append(f"gerber archive is empty: {path}")
            elif key in {"bom_path", "cpl_path"}:
                if len(_csv_rows(path)) < 2:
                    artifact_errors.append(f"{key} has no data rows: {path}")
        except (OSError, UnicodeError, csv.Error, zipfile.BadZipFile) as exc:
            artifact_errors.append(f"{key} is invalid: {exc}")

    drc_errors: list[str] = []
    try:
        sch_error_count = int(report_data.get("sch_drc_errors", 0))
    except (TypeError, ValueError):
        sch_error_count = -1
    if (not bool(report_data.get("sch_drc_passed")) or sch_error_count != 0
            or not bool(report_data.get("pcb_drc_passed"))):
        drc_errors.append("schematic and PCB DRC must pass with zero schematic errors")

    reopen_errors: list[str] = []
    try:
        reopen_runs = int(report_data.get("cold_reopen_runs", 0))
    except (TypeError, ValueError):
        reopen_runs = 0
    if reopen_runs < 1 or not bool(report_data.get("cold_reopen_deterministic")):
        reopen_errors.append("at least one deterministic cold reopen is required")

    semantic_errors: list[str] = []
    exported_bom = report_data.get("exported_bom_rows")
    if exported_bom is None and report_data.get("bom_path"):
        try:
            exported_bom = _bom_rows_from_csv(
                _report_path(report_data["bom_path"], report_path, output_dir)
            )
        except (OSError, UnicodeError, csv.Error):
            exported_bom = []
    exported_bom = exported_bom if isinstance(exported_bom, list) else []
    expected_by_ref = {str(row["refdes"]).upper(): row for row in design.bom}
    exported_by_ref = {
        _row_text(row, "refdes", "designator").upper(): row
        for row in exported_bom if isinstance(row, dict) and _row_text(row, "refdes", "designator")
    }
    missing_refdes = sorted(set(expected_by_ref) - set(exported_by_ref))
    unexpected_refdes = sorted(set(exported_by_ref) - set(expected_by_ref))
    if not exported_bom:
        semantic_errors.append("exported BOM is empty")
    if missing_refdes:
        semantic_errors.append(f"BOM is missing refdes: {', '.join(missing_refdes)}")
    if unexpected_refdes:
        semantic_errors.append(f"BOM has unexpected refdes: {', '.join(unexpected_refdes)}")
    for refdes in sorted(set(expected_by_ref) & set(exported_by_ref)):
        if not _bom_identity_matches(expected_by_ref[refdes], exported_by_ref[refdes]):
            semantic_errors.append(f"BOM identity mismatch for {refdes}")

    expected_nets: dict[str, set[tuple[str, str]]] = {}
    for row in design.circuit_ir.get("pin_connections", []):
        net = str(row["net"])
        if net.upper().startswith("NC_"):
            continue
        expected_nets.setdefault(net, set()).add(
            (str(row["refdes"]).upper(), str(row["pad_number"]).strip().upper())
        )
    expected_multi = {net: pads for net, pads in expected_nets.items() if len(pads) >= 2}
    exported_nets = _normalized_net_pads(report_data.get("exported_netlist_rows"))
    if not exported_nets:
        semantic_errors.append("exported netlist is empty")
    exported_by_name = {_alnum_upper(net): (net, pads) for net, pads in exported_nets.items()}
    matched_nets: dict[str, str] = {}
    for net, pads in sorted(expected_multi.items()):
        candidates = [name for name, exported_pads in exported_nets.items() if pads <= exported_pads]
        if not candidates:
            semantic_errors.append(f"netlist pins for {net} are disconnected or split")
            continue
        matched_nets[net] = candidates[0]
    if len(set(matched_nets.values())) != len(matched_nets):
        for exported in sorted(set(matched_nets.values())):
            nets = sorted(net for net, name in matched_nets.items() if name == exported)
            if len(nets) > 1:
                semantic_errors.append(f"distinct nets collapsed into {exported}: {', '.join(nets)}")
    for net in design.circuit_ir.get("locked_nets", []):
        named = exported_by_name.get(_alnum_upper(net))
        if named is None and net in matched_nets:
            exported_name = matched_nets[net]
            named = (exported_name, exported_nets[exported_name])
        expected = expected_nets.get(net, set())
        if not named:
            semantic_errors.append(f"locked net {net} is missing from the exported netlist")
            continue
        if not expected <= named[1]:
            semantic_errors.append(f"locked net {net} has disconnected or split pins")
        other_pads = set().union(*(
            pads for other_net, pads in expected_nets.items() if other_net != net
        )) & named[1]
        if other_pads:
            semantic_errors.append(f"locked net {net} is shorted to pins from another net")

    raw_pcb = report_data.get("pcb_metrics")
    pcb_metrics: dict[str, Any] = {}
    pcb_errors: list[str] = []
    if raw_pcb is not None or require_pcb_metrics:
        if not isinstance(raw_pcb, dict):
            pcb_errors.append("pcb_metrics must be a JSON object")
        else:
            pcb_metrics = dict(raw_pcb)
            unrouted = raw_pcb.get("unrouted_net_count")
            if isinstance(unrouted, bool) or not isinstance(unrouted, int) or unrouted != 0:
                pcb_errors.append("pcb_metrics.unrouted_net_count must be integer 0")
            track_length = raw_pcb.get("total_track_length_mm")
            if (isinstance(track_length, bool) or not isinstance(track_length, (int, float))
                    or not math.isfinite(track_length) or track_length <= 0):
                pcb_errors.append("pcb_metrics.total_track_length_mm must be finite and > 0")
            else:
                pcb_metrics["total_track_length_mm"] = float(track_length)
            via_count = raw_pcb.get("via_count")
            if isinstance(via_count, bool) or not isinstance(via_count, int) or via_count < 0:
                pcb_errors.append("pcb_metrics.via_count must be an integer >= 0")
            if "track_segment_count" in raw_pcb:
                segments = raw_pcb["track_segment_count"]
                if isinstance(segments, bool) or not isinstance(segments, int) or segments < 1:
                    pcb_errors.append("pcb_metrics.track_segment_count must be an integer >= 1")
            else:
                pcb_metrics["track_segment_count"] = None
            clearance = raw_pcb.get("min_clearance_mm")
            if clearance is not None:
                if (isinstance(clearance, bool) or not isinstance(clearance, (int, float))
                        or not math.isfinite(clearance) or clearance < 0):
                    pcb_errors.append("pcb_metrics.min_clearance_mm must be finite and >= 0")
                else:
                    pcb_metrics["min_clearance_mm"] = float(clearance)
            else:
                pcb_metrics["min_clearance_mm"] = None

    checks = {
        "artifacts": not artifact_errors,
        "drc": not drc_errors,
        "cold_reopen": not reopen_errors,
        "semantic": not semantic_errors,
        "pcb_metrics": not pcb_errors,
    }
    reasons.extend(artifact_errors)
    reasons.extend(drc_errors)
    reasons.extend(reopen_errors)
    reasons.extend(semantic_errors)
    reasons.extend(pcb_errors)
    passed = all(checks.values())
    error_code = None
    for check, code in (("artifacts", "ARTIFACT_INVALID"), ("drc", "DRC_FAILED"),
                        ("cold_reopen", "COLD_REOPEN_FAILED"), ("semantic", "DESIGN_MISMATCH"),
                        ("pcb_metrics", "PCB_METRICS_FAILED")):
        if not checks[check]:
            error_code = code
            break
    return LiveEdaVerificationResult(
        passed=passed,
        delivered=passed,
        status="live_eda_delivered" if passed else str(error_code),
        error_code=error_code,
        reasons=reasons,
        checks=checks,
        bom_summary={
            "expected_count": len(expected_by_ref),
            "exported_count": len(exported_by_ref),
            "missing_refdes": missing_refdes,
            "unexpected_refdes": unexpected_refdes,
        },
        netlist_summary={
            "expected_multi_pin_nets": len(expected_multi),
            "exported_nets": len(exported_nets),
            "matched_expected_nets": len(matched_nets),
        },
        bom_metrics=compute_bom_cost_metrics(design.bom),
        pcb_metrics=pcb_metrics,
    )
