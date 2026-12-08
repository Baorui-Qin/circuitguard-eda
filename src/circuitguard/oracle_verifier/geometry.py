"""Package geometry is expressed in a fixed top-down board coordinate frame."""

import re

from circuitguard.contracts import (
    CheckRecord, DatasheetPackageTable, DatasheetPinEntry, PhysicalNetlistRow, VerdictStatus,
)
from circuitguard.ir import Layer

from .evidence_gate import CheckResult, variant_footnote


_QUADRANTS = ("Q1", "Q2", "Q3", "Q4")
_MIRROR = {"Q1": "Q2", "Q2": "Q1", "Q3": "Q4", "Q4": "Q3"}
_GROUND = {"GND", "VSS", "AGND", "DGND", "PGND", "GROUND", "0"}
_POWER = {"VIN", "IN", "VDD", "VBUS", "VCC", "VOUT", "OUT"}


def is_ground(name: str) -> bool:
    return name.upper() in _GROUND


def ground_pin_name(name: str) -> bool:
    return is_ground(name) or name.upper() in {"EPAD", "EP", "THERMAL_PAD", "DAP"}


def datasheet_ground_pin(pin: DatasheetPinEntry) -> bool:
    return (ground_pin_name(pin.pin_name) or pin.pin_type.upper() == "GROUND"
            or bool(re.search(r"\b(?:GND|GROUND)\b", pin.function, re.IGNORECASE)))


def expected_pin1_quadrant(base_quadrant: str, layer: Layer | str, rotation_deg: float) -> str:
    if rotation_deg % 90 != 0:
        raise ValueError("quadrant alone cannot establish pin 1 for a non-quarter-turn rotation")
    index = _QUADRANTS.index(base_quadrant)
    if Layer(layer) is Layer.BOTTOM:
        index = _QUADRANTS.index(_MIRROR[base_quadrant])
    return _QUADRANTS[(index + int(rotation_deg // 90)) % 4]


def expected_board_chirality(datasheet_chirality: str, layer: Layer | str) -> str:
    opposite = {"CCW": "CW", "CW": "CCW"}
    if datasheet_chirality not in opposite:
        raise ValueError(f"invalid datasheet chirality {datasheet_chirality}")
    return opposite[datasheet_chirality] if Layer(layer) is Layer.BOTTOM else datasheet_chirality


def check_pin1_and_chirality(
    component_refdes: str, mpn: str, placed_layer: Layer | str, rotation_deg: float,
    placed_pin1_quadrant: str, placed_chirality: str, datasheet_table: DatasheetPackageTable,
    *, placed_pin_map: dict[str, str] | None = None,
    exported_netlist: list[PhysicalNetlistRow] | None = None,
) -> CheckResult:
    errors: list[str] = []
    if datasheet_table.mpn != mpn:
        errors.append(f"package table is for {datasheet_table.mpn}, not {mpn}")
    if issue := variant_footnote(datasheet_table.provenance.footnotes, mpn):
        errors.append(issue)
    expected = expected_board_chirality(datasheet_table.chirality, placed_layer)
    if placed_chirality != expected:
        errors.append(f"mirror-footprint chirality {placed_chirality}, expected {expected}")
    uncertainty = ""
    try:
        quadrant = expected_pin1_quadrant(datasheet_table.pin_1_quadrant, placed_layer, rotation_deg)
        if placed_pin1_quadrant != quadrant:
            errors.append(f"pin 1 is in {placed_pin1_quadrant}, expected {quadrant}")
    except ValueError as exc:
        uncertainty = f"{component_refdes}: {exc}"
    pins = {p.pin_number: p.pin_name for p in datasheet_table.pins}
    if placed_pin_map is not None:
        # ComponentIR uses logical name -> pad; physical pin tables use pad -> name.
        if placed_pin_map != pins and {pad: name for name, pad in placed_pin_map.items()} != pins:
            errors.append(f"pin mapping {placed_pin_map} does not match datasheet {pins}")
        elif len(placed_pin_map) != len(pins):
            errors.append("duplicate or missing pin mapping")
    if exported_netlist is not None:
        ground_pads = {p.pin_number for p in datasheet_table.pins if datasheet_ground_pin(p)}
        rows = [r for r in exported_netlist if r.refdes == component_refdes]
        if {r.pad_number for r in rows} != pins.keys() or len(rows) != len(pins):
            errors.append("physical pad set does not match datasheet")
        for r in rows:
            name = pins.get(r.pad_number, "").upper()
            if (r.pad_number in ground_pads and not is_ground(r.net)) or (name in _POWER and is_ground(r.net)):
                errors.append(f"pad {r.pad_number} ({name}) on {r.net}: power/GND mismatch")
    errors = [f"{component_refdes}: {s}" for s in errors]
    status = VerdictStatus.FAIL if errors else VerdictStatus.UNKNOWN if uncertainty else VerdictStatus.PASS
    return status, [CheckRecord(f"geometry:{component_refdes}", "geometry", status,
                                "; ".join(errors) or uncertainty or "Placement and package pinout agree")], errors
