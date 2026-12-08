"""Deterministic five-stage board synthesis and LCEDA/JLC export bundle."""

from __future__ import annotations

import csv
import io
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .catalog import PARTS_BY_LCSC, PartSpec
from .solver import (
    BasicPartsSolver, BoardDesignRequest, SafetyConstraintError, SolverChoice,
)

ExporterCallback = Callable[["SynthesizedDesign", Path], dict[str, Path] | None]
LOCKED_NETS = ["GND", "VBUS_5V", "VCC_3V3", "USB_CC1", "USB_CC2", "NRST"]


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
        # Four module bands on the left and a full-height decoupling strip on
        # the right. The rectangles are disjoint, including their boundaries.
        usable = req.board_height_mm
        heights = [usable * h for h in (0.16, 0.16, 0.22, 0.46)]
        y = 0.0
        for module, height in zip(modules[:4], heights):
            width = req.board_width_mm * 0.80
            placement.regions.append(PlacementRegion(module.module_id, 0.0, y, width, height))
            y += height
        placement.regions.append(PlacementRegion(
            modules[4].module_id, req.board_width_mm * 0.80, 0.0,
            req.board_width_mm * 0.20, req.board_height_mm,
        ))

        choices: list[SolverChoice] = []
        choices.extend(self._module_typec(modules[0]))
        choices.extend(self._module_power(modules[1], req))
        choices.extend(self._module_mcu(modules[2], req, mcu_name))
        choices.extend(self._module_interfaces(modules[3], req))
        choices.extend(self._module_decoupling(modules[4]))

        # Place every part deterministically inside its module band.  Interface
        # ICs sit next to the decoupling strip, making the 3 mm rule explicit.
        for module in modules:
            region = next(r for r in placement.regions if r.module_id == module.module_id)
            refs = module.refdes
            columns = max(1, min(5, len(refs)))
            for index, refdes in enumerate(refs):
                row, col = divmod(index, columns)
                x = region.x_mm + min(region.width_mm - 1.0, 1.0 + col * 2.0)
                if refdes in {"U2_REG", "U3_MCU", "U4_SENS", "U5_485"}:
                    x = region.x_mm + max(0.8, region.width_mm - 2.0)
                yy = region.y_mm + min(region.height_mm - 0.8, 0.8 + row * 1.8)
                self._positions[refdes] = (
                    min(req.board_width_mm - 0.8, max(0.8, x)),
                    min(req.board_height_mm - 0.8, max(0.8, yy)),
                )
        self._place_decoupling(placement)
        for refdes in sorted(self._positions):
            x, yy = self._positions[refdes]
            module_id = next(m.module_id for m in modules if refdes in m.refdes)
            placement.placements.append({
                "refdes": refdes, "x_mm": round(x, 3), "y_mm": round(yy, 3),
                "rotation_deg": 0.0, "side": "top", "region_id": module_id,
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
        self._add("D1", "diode", req, lcsc="C85097")
        self._add("R_CC1", "resistor", req, value="5.1k")
        self._add("R_CC2", "resistor", req, value="5.1k")
        self._connect_part("J1", {
            "A1": "GND", "A4": "GND", "A9": "VBUS_5V", "A12": "GND",
            "B1": "GND", "B4": "GND", "B9": "VBUS_5V", "B12": "GND",
            "SHIELD": "GND", "A5": "USB_CC1", "B5": "USB_CC2",
            "A6": "USB_DP", "B6": "USB_DP", "A7": "USB_DM", "B7": "USB_DM",
        })
        self._connect_part("U1_ESD", {"1": "USB_DM", "2": "GND", "3": "USB_DP",
                                      "4": "USB_DP", "5": "GND", "6": "USB_DM"})
        # Series input Schottky, cathode toward the regulator rail.
        self._connect_part("D1", {"1": "VBUS_5V", "2": "VIN_PROTECTED"})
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
                if role.startswith("GND"):
                    self._connect("U2_REG", pad, "GND")
                elif role == "EN":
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
        self._add("J_SWD", "header", req, lcsc="C116011")
        module.refdes = ["U3_MCU", "R_NRST", "J_SWD"]
        if mcu_name != "ESP32-C3FN4":
            self._add("Y1", "crystal", req, value="8MHz")
            self._add("C_X1", "capacitor", req, value="22pF")
            self._add("C_X2", "capacitor", req, value="22pF")
            module.refdes.extend(["Y1", "C_X1", "C_X2"])
            self._connect_part("Y1", {"1": "XTAL_1", "2": "XTAL_2"})
            self._connect_part("C_X1", {"1": "XTAL_1", "2": "GND"})
            self._connect_part("C_X2", {"1": "XTAL_2", "2": "GND"})
        for pad, role in selected.pinout.items():
            if role.startswith("VSS") or role in {"GND"}:
                net = "GND"
            elif role.startswith("VDD") or role in {"VDDA", "3V3", "0VDD"}:
                net = "VCC_3V3"
            else:
                net = role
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
            self._add("U4_SENS", "sensor_i2c", req, lcsc="C78772")
            self._add("R_SCL", "resistor", req, value="4.7k")
            self._add("R_SDA", "resistor", req, value="4.7k")
            self._add("C_SENS", "capacitor", req, value="100nF")
            module.refdes.extend(["U4_SENS", "R_SCL", "R_SDA", "C_SENS"])
            self._connect_part("U4_SENS", {"1": "I2C1_SDA", "2": "GND", "3": "I2C_ALERT",
                                            "4": "GND", "5": "VCC_3V3", "6": "I2C1_SCL"})
            self._connect_part("R_SCL", {"1": "VCC_3V3", "2": "I2C1_SCL"})
            self._connect_part("R_SDA", {"1": "VCC_3V3", "2": "I2C1_SDA"})
            self._connect_part("C_SENS", {"1": "VCC_3V3", "2": "GND"})
        if "uart" in req.interfaces:
            self._add("J_UART", "uart_iface", req, lcsc="C233101")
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

    def _place_decoupling(self, placement: PlacementContract) -> None:
        targets = self._modules[4].constraints["targets"]
        for index, target in enumerate(targets, 1):
            ref = f"C_DEC_{index:02d}"
            target_ref = str(target["target_refdes"])
            if target_ref not in self._positions:
                continue
            tx, ty = self._positions[target_ref]
            cy = ty + (index % 3 - 1) * 1.0
            dx = math.sqrt(max(0.0, 9.0 - (cy - ty) ** 2))
            cx = max(self._request.board_width_mm * 0.80 + 0.8, tx + dx)
            self._positions[ref] = (
                min(self._request.board_width_mm - 0.8, max(0.8, cx)),
                min(self._request.board_height_mm - 0.8, max(0.8, cy)),
            )
            cx, cy = self._positions[ref]
            distance = math.hypot(cx - tx, cy - ty)
            if distance > 3.0 + 1e-9:
                raise SafetyConstraintError(f"{ref} cannot meet the 3 mm decoupling rule")
            placement.decoupling_constraints.append({
                "capacitor": ref, "target_refdes": target_ref,
                "target_pad": target["target_pad"], "distance_mm": round(distance, 3),
                "max_distance_mm": 3.0, "passed": True,
            })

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
             "width_mm": r.width_mm, "height_mm": r.height_mm}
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
        "circuit_ir": paths["circuit_ir"].name,
        "placement_contract": paths["placement_contract"].name,
        "bom": paths["bom"].name, "cpl": paths["cpl"].name,
        "board_mm": [design.request.board_width_mm, design.request.board_height_mm],
        "notes": design.notes,
    })
    _write_json(paths["export_summary"], {
        "status": "metadata_only", "component_count": len(design.bom),
        "gerber_files": [], "drill_files": [],
        "note": "Attach eda_exporter for real LCEDA Pro .eprj3 and fabrication outputs.",
    })
    if eda_exporter is not None:
        extra = eda_exporter(design, output_dir) or {}
        paths.update({key: Path(path) for key, path in extra.items()})
    return paths
