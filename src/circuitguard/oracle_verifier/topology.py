"""Connectivity invariants measured by physical (reference, pad) identity."""

import re

from circuitguard.contracts import CheckRecord, DatasheetPackageTable, ExportedBoardSnapshot, VerdictStatus
from circuitguard.ir import CircuitIR, ComponentIR, PinDirection

from .evidence_gate import CheckResult
from .geometry import datasheet_ground_pin, ground_pin_name, is_ground, _POWER


Pad = tuple[str, str]


def connections(ir: CircuitIR, snapshot: ExportedBoardSnapshot | None = None
                ) -> tuple[dict[Pad, str], list[str]]:
    if snapshot is not None:
        return {(r.refdes, r.pad_number): r.net for r in snapshot.netlist}, []
    pads = {(c.refdes, p.pin_number): p.net for c in ir.components.values()
            for p in c.pins.values() if p.net is not None}
    errors: list[str] = []
    for c in ir.components.values():
        for name, num in c.pin_map.items():
            named = {p.pin_number for p in c.pins.values() if p.pin_name == name}
            if named and num not in named:
                errors.append(f"{c.refdes}: pin map moves {name} from {sorted(named)} to {num}")
    for net in ir.nets.values():
        for node in net.nodes:
            key = node.refdes, node.pad_number
            c = ir.components.get(node.refdes)
            if c is None or (c.pins and node.pad_number not in c.pins):
                errors.append(f"{net.name}: unknown component/pad {key}")
            elif node.pin_name and (c.pins or c.pin_map):
                names = {name for name, pad in c.pin_map.items() if pad == node.pad_number}
                if node.pad_number in c.pins:
                    names.add(c.pins[node.pad_number].pin_name)
                if node.pin_name not in names:
                    errors.append(f"{key}: net node name {node.pin_name} disagrees with pin definition")
            if key in pads and pads[key] != net.name:
                errors.append(f"{key}: assigned both {pads[key]} and {net.name}")
            pads[key] = net.name
    return pads, errors


def named_pads(c: ComponentIR) -> dict[str, str]:
    return {**{p.pin_name.upper(): p.pin_number for p in c.pins.values()},
            **{name.upper(): pad for name, pad in c.pin_map.items()}}


def _inductors(ir: CircuitIR, pads: dict[Pad, str], sw: str | None, rail: str) -> list[ComponentIR]:
    if sw is None or sw == rail:
        return []
    return [c for c in ir.components.values() if c.refdes.upper().startswith("L")
            and {n for (r, _), n in pads.items() if r == c.refdes} == {sw, rail}]


def _regulates(c: ComponentIR, pads: dict[Pad, str], rail: str, ir: CircuitIR) -> bool:
    names = named_pads(c)
    if "GND" not in names or not {"IN", "VIN"} & names.keys():
        return False
    if any(pads.get((c.refdes, names[p])) == rail for p in ("VOUT", "OUT") if p in names):
        return True
    return bool(_inductors(ir, pads, pads.get((c.refdes, names.get("SW", ""))), rail))


def locked(ir: CircuitIR) -> set[str]:
    return set(ir.locked_nets) | {name for name, net in ir.nets.items() if net.locked}


def locked_errors(ir: CircuitIR, actual_locked: set[str], pads: dict[Pad, str]) -> list[str]:
    before, errors = connections(ir)
    for name in sorted(locked(ir)):
        if name not in actual_locked:
            errors.append(f"{name}: lock removed")
        old = {p for p, net in before.items() if net == name}
        new = {p for p, net in pads.items() if net == name}
        if old != new:
            errors.append(f"{name}: locked membership removed {sorted(old-new)}, added {sorted(new-old)}")
    return errors


def _result(check_id: str, errors: list[str]) -> CheckResult:
    status = VerdictStatus.FAIL if errors else VerdictStatus.PASS
    return status, [CheckRecord(check_id, "topology", status,
                                "; ".join(errors) or "Invariant satisfied")], errors


def check_locked_nets_invariance(baseline_ir: CircuitIR, snapshot: ExportedBoardSnapshot) -> CheckResult:
    errors = locked_errors(baseline_ir, set(snapshot.locked_nets), connections(baseline_ir, snapshot)[0])
    expected_hash = baseline_ir.metadata.get("copper_locked_nets_hash")
    if expected_hash and snapshot.copper_locked_nets_hash and expected_hash != snapshot.copper_locked_nets_hash:
        errors.append("locked copper hash changed")
    return _result("locked_nets", errors)


def _rd(value: str | None) -> bool:
    matched = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(k?)\s*(?:ohms?|\u03a9)?",
                           (value or "").strip(), flags=re.I)
    return bool(matched and 4590 <= float(matched[1]) * (1000 if matched[2] else 1) <= 5610)


def _open(net: str) -> bool:
    return net.upper() in {"", "NC", "N/C", "UNCONNECTED", "FLOATING"}


def check_typec_cc_invariants(ir: CircuitIR, snapshot: ExportedBoardSnapshot | None = None) -> CheckResult:
    pads, errors = connections(ir, snapshot)
    values = ({r.refdes: r.value for r in snapshot.bom} if snapshot is not None else
              {ref: c.value for ref, c in ir.components.items()})
    for c in ir.components.values():
        names = named_pads(c)
        tags = [c.refdes, c.mpn, c.package, c.footprint, *map(str, c.attributes.values())]
        if not ({"CC1", "CC2"} <= names.keys() or any(
            re.search(r"(?:USB[-_ ]*)?TYPE[-_ ]*C(?![A-Z0-9])", tag, re.I) for tag in tags
        )):
            continue
        cc = [pads.get((c.refdes, names.get(name, "")), "") for name in ("CC1", "CC2")]
        if cc[0] == cc[1] or any(_open(net) or is_ground(net) for net in cc):
            errors.append(f"{c.refdes}: CC1 and CC2 need distinct non-ground nets, found {cc}")
        matches_by_net = {net: set() for net in cc}
        for net, matches in matches_by_net.items():
            for ref, value in values.items():
                if ref.upper().startswith("R") and _rd(value):
                    ends = [n for (r, _), n in pads.items() if r == ref]
                    if len(ends) == 2 and net in ends and any(is_ground(n) for n in ends):
                        matches.add(ref)
            if not matches:
                errors.append(f"{c.refdes}: {net} lacks an independent 4.59-5.61 kOhm pull-down to GND")
        first, second = (matches_by_net[net] for net in cc)
        if first & second or len(first | second) < 2:
            errors.append(f"{c.refdes}: CC1 and CC2 require two distinct pull-down resistors")
    return _result("typec_cc", errors)


def check_regulator_port_invariants(ir: CircuitIR, snapshot: ExportedBoardSnapshot | None = None
                                    ) -> CheckResult:
    pads, errors = connections(ir, snapshot)
    for c in ir.components.values():
        names = named_pads(c)
        for pad in _ground_pads(c):
            net = pads.get((c.refdes, pad))
            if net is not None and not is_ground(net):
                errors.append(f"{c.refdes}.{pad}: ground pad connected to {net!r}")
        inputs = {"VIN", "IN"} & names.keys()
        if not inputs or "GND" not in names or not {"VOUT", "OUT", "SW", "FB"} & names.keys():
            continue
        ports = set(names.items()) | {(p.pin_name.upper(), p.pin_number) for p in c.pins.values()}
        nets = [(name, pads.get((c.refdes, pad), "")) for name, pad in sorted(ports)]
        vins = {net for name, net in nets if name in inputs}
        if any(is_ground(n) or _open(n) for n in vins):
            errors.append(f"{c.refdes}: VIN grounded or floating")
        for name, net in nets:
            if name == "GND" and not is_ground(net):
                errors.append(f"{c.refdes}: GND pad connected to {net!r}")
            if name not in {"VOUT", "OUT", "SW", "FB"}:
                continue
            if _open(net) or is_ground(net) or (name != "FB" and net in vins):
                errors.append(f"{c.refdes}: invalid {name} net {net!r}")
            if name in {"SW", "FB"}:
                prefix = "L" if name == "SW" else "R"
                candidates = {r for (r, _), n in pads.items() if n == net and r != c.refdes
                              and r in ir.components and r.upper().startswith(prefix)}
                if not any(r in candidates and n != net and not _open(n) for (r, _), n in pads.items()):
                    errors.append(f"{c.refdes}: {name} needs a connected {prefix} component")
    return _result("regulator_ports", errors)


def _ground_pads(c: ComponentIR) -> set[str]:
    return ({pad for name, pad in c.pin_map.items() if ground_pin_name(name)}
            | {p.pin_number for p in c.pins.values()
               if p.direction is PinDirection.GROUND or ground_pin_name(p.pin_name)})


_STANDARD_RAILS = {"VBUS": 5.0, "VBUS_5V": 5.0, "VCC_5V": 5.0, "5V": 5.0,
                   "VCC_3V3": 3.3, "3V3": 3.3}


def _rail_voltages(ir: CircuitIR, pads: dict[Pad, str]) -> dict[str, float]:
    voltages = {}
    for rail in ir.power_rails:
        for c in ir.components.values():
            if _regulates(c, pads, rail.rail_name, ir):
                for name, pad in named_pads(c).items():
                    if name in {"VIN", "IN"} and (net := pads.get((c.refdes, pad))):
                        voltages[net] = max(voltages.get(net, rail.vin_max_v), rail.vin_max_v)
    voltages.update({r.rail_name: r.vout_nom_v * (1 + r.vout_tol_pct / 100) for r in ir.power_rails})
    return {**{n: _STANDARD_RAILS[n.upper()] for n in pads.values() if n.upper() in _STANDARD_RAILS},
            **voltages}


def check_io_voltage_compatibility(ir: CircuitIR, snapshot: ExportedBoardSnapshot | None = None
                                   ) -> CheckResult:
    pads, errors = connections(ir, snapshot)
    rails = _rail_voltages(ir, pads)
    pullups: dict[str, set[str]] = {}
    resistor_nets: dict[str, list[str]] = {}
    for (ref, _), net in pads.items():
        if ref in ir.components and ref.upper().startswith("R") and len(ir.components[ref].pins) <= 2:
            resistor_nets.setdefault(ref, []).append(net)
    for ends in resistor_nets.values():
        if len(ends) == 2:
            for net, supply in (ends, reversed(ends)):
                if supply in rails and not _open(net) and not is_ground(net):
                    pullups.setdefault(net, set()).add(supply)
    for c in ir.components.values():
        for p in c.pins.values():
            net = pads.get((c.refdes, p.pin_number))
            if net is None or p.voltage_max_v is None:
                continue
            for supply in sorted(pullups.get(net, set()) | ({net} if net in rails else set())):
                if rails[supply] > p.voltage_max_v:
                    errors.append(f"{c.refdes}.{p.pin_name} on {net}: {supply} at {rails[supply]:g} V "
                                  f"exceeds pin limit {p.voltage_max_v:g} V")
    return _result("io_voltage_compatibility", errors)


def check_interface_direction_invariants(ir: CircuitIR, snapshot: ExportedBoardSnapshot | None = None
                                         ) -> CheckResult:
    pads, errors = connections(ir, snapshot)
    supply = set(_rail_voltages(ir, pads))
    supply.update(n.name for n in ir.nets.values() if n.net_class.upper() in {"POWER", "GROUND"})
    signals: dict[str, list[tuple[str, str, PinDirection]]] = {}
    for c in ir.components.values():
        for p in c.pins.values():
            net = pads.get((c.refdes, p.pin_number), "")
            if p.direction in {PinDirection.POWER_IN, PinDirection.POWER_OUT, PinDirection.GROUND}:
                supply.add(net)
            if not _open(net) and not is_ground(net) and net.upper() not in {"VIN", "VDD", "VCC", "VOUT"}:
                signals.setdefault(net, []).append((c.refdes, p.pin_name.upper(), p.direction))
    for net, pins in signals.items():
        if net in supply or len(pins) < 2:
            continue
        drivers = [f"{r}.{name}" for r, name, d in pins if d is PinDirection.OUTPUT]
        if len(drivers) >= 2:
            errors.append(f"{net}: driver-to-driver contention: {', '.join(drivers)}")
        tx = any(name.startswith("TX") for _, name, _ in pins)
        rx = any(name.startswith("RX") for _, name, _ in pins)
        if (tx and not rx and not any(d is PinDirection.INPUT for _, _, d in pins)
                or rx and not tx and not drivers):
            errors.append(f"{net}: UART TX/RX swap or missing counterpart")
    return _result("interface_direction", errors)


def check_cold_reopen_netlist_consistency(
    ir: CircuitIR, snapshot: ExportedBoardSnapshot, package_tables: dict[str, DatasheetPackageTable],
) -> CheckResult:
    expected, errors = connections(ir)
    actual, _ = connections(ir, snapshot)
    if ir.project_id != snapshot.project_id or snapshot.reopen_count < 1:
        errors.append("export is not a reopened board from the target project")
    bom = {r.refdes: r for r in snapshot.bom}
    if bom.keys() != ir.components.keys():
        errors.append(f"BOM reference difference: {sorted(bom.keys() ^ ir.components.keys())}")
    for ref, c in ir.components.items():
        row = bom.get(ref)
        if row is None:
            continue
        if row.mpn != c.mpn:
            errors.append(f"{ref}: BOM {row.mpn} != IR {c.mpn}")
        for field in ("package", "footprint", "lcsc_part", "value"):
            want = getattr(c, field)
            if want and getattr(row, field) != want:
                errors.append(f"{ref}: BOM {field} differs from IR")
        if (row.layer != c.layer or (row.rotation_deg - c.rotation_deg) % 360 or
                row.chirality != c.chirality or row.pin_1_quadrant != c.pin_1_quadrant):
            errors.append(f"{ref}: BOM placement differs from IR")
        table = package_tables.get(c.mpn)
        if table:
            if table.mpn != row.mpn or (row.package and table.package != row.package):
                errors.append(f"{ref}: BOM does not match datasheet package")
            nums = {pad for r, pad in actual if r == ref}
            if nums != {p.pin_number for p in table.pins}:
                errors.append(f"{ref}: exported pad numbers differ from datasheet")
            for p in table.pins:
                net = actual.get((ref, p.pin_number), "")
                if ((datasheet_ground_pin(p) and not is_ground(net)) or
                        (p.pin_name.upper() in _POWER and is_ground(net))):
                    errors.append(f"{ref}.{p.pin_number} ({p.pin_name}): incompatible net {net!r}")
        for pad in _ground_pads(c):
            if not is_ground(actual.get((ref, pad), "")):
                errors.append(f"{ref}.{pad}: ground pad not grounded")
    for key in sorted(actual.keys() | expected.keys()):
        if key not in expected and _open(actual[key]) and key[0] in ir.components:
            comp = ir.components[key[0]]
            table = package_tables.get(comp.mpn)
            if key[1] in comp.pins or (table and any(p.pin_number == key[1] for p in table.pins)):
                continue
        if actual.get(key) != expected.get(key):
            errors.append(f"{key}: expected net {expected.get(key)!r}, exported {actual.get(key)!r}")
    return _result("cold_reopen", errors)
