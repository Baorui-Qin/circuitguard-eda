"""Independent adjudication of a proposed ECO and its observed physical result."""

from copy import deepcopy
from dataclasses import dataclass, field, replace
import re

from circuitguard.contracts import (
    CheckRecord, DatasheetPackageTable, EvidenceBundle, ExportedBoardSnapshot, OperatingConditions,
    PhysicalBomRow, Qualifier, VerificationVerdict, VerdictStatus, issue_release_token,
)
from circuitguard.ir import (
    AddModuleInterface, CircuitIR, ComponentIR, EcoPatch, ModuleInterfaceContract, NeedEvidence,
    NetIR, NetNode, PinDefinition, PinRemap, ReplacePart, UpdatePassive, sha256_digest,
)

from .evidence_gate import (
    CheckResult, ClaimSpec, EvidenceResult, evaluate_claim, guarantee_problem, variant_problem,
)
from .geometry import check_pin1_and_chirality, datasheet_ground_pin, is_ground, _POWER
from .power_oracle import verify_power_rails
from .topology import (
    _ground_pads, _regulates, check_cold_reopen_netlist_consistency, check_interface_direction_invariants,
    check_io_voltage_compatibility, check_locked_nets_invariance,
    check_regulator_port_invariants, check_typec_cc_invariants, connections, locked, locked_errors,
)


@dataclass
class _Audit:
    checks: list[CheckRecord] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    needs: list[NeedEvidence] = field(default_factory=list)

    def add(self, result: CheckResult | EvidenceResult) -> None:
        self.checks.extend(result[1])
        self.errors.extend(result[2])
        if len(result) == 4:
            self.needs.extend(result[3])
        elif result[0] is VerdictStatus.UNKNOWN:
            for check in result[1]:
                if check.status is VerdictStatus.UNKNOWN:
                    self.needs.append(NeedEvidence(check.check_id, "pin_1_location", check.check_id,
                                      "MAX", "GUARANTEED", {}, check.message,
                                      "Provide pin-1 coordinates in the package and board frames."))

    def fail(self, key: str, reason: str) -> None:
        self.errors.append(reason)
        self.checks.append(CheckRecord(key, "eco", VerdictStatus.FAIL, reason))

    def missing(self, target: str, parameter: str, reason: str, action: str) -> None:
        key = f"{target}:{parameter}"
        self.checks.append(CheckRecord(key, "evidence", VerdictStatus.UNKNOWN, reason))
        self.needs.append(NeedEvidence(key, parameter, target, "MAX", "GUARANTEED", {}, reason, action))


def _bundles(supplied: list[EvidenceBundle] | dict[str, EvidenceBundle] | None,
             audit: _Audit) -> dict[str, EvidenceBundle]:
    result: dict[str, EvidenceBundle] = {}
    for b in supplied.values() if isinstance(supplied, dict) else supplied or []:
        group = result.setdefault(b.mpn, EvidenceBundle(b.bundle_id, b.mpn))
        by_id = {p.evidence_id: p for p in group.parameters}
        for p in b.parameters:
            if p.evidence_id not in by_id:
                group.parameters.append(p)
            elif p != by_id[p.evidence_id]:
                audit.fail(p.evidence_id, f"{b.mpn}: conflicting definitions of {p.evidence_id}")
        group.package_tables.extend(b.package_tables)
    return result


def _table(c: ComponentIR | PhysicalBomRow, bundles: dict[str, EvidenceBundle], audit: _Audit,
           required: bool) -> DatasheetPackageTable | None:
    tables = bundles[c.mpn].package_tables if c.mpn in bundles else []
    matches = [t for t in tables if t.mpn == c.mpn and (not c.package or t.package == c.package)]
    if not matches:
        if tables:
            audit.fail(c.refdes, f"{c.refdes}: {c.mpn}/{c.package} contradicts supplied package table")
        elif required:
            audit.missing(c.mpn, "package_table", f"No package/pin table for {c.refdes}",
                          "Supply the exact replacement variant's package and numbered pin table.")
        return None
    if len({t.package for t in matches}) > 1:
        audit.missing(c.mpn, "package", f"{c.refdes}: MPN has multiple possible packages",
                      "Identify the placed package to select the numbered pin table.")
        return None
    pinouts = {(t.chirality, t.pin_1_quadrant, tuple(sorted((p.pin_number, p.pin_name)
                for p in t.pins))) for t in matches}
    if len(pinouts) > 1:
        audit.fail(c.refdes, f"{c.refdes}: contradictory datasheet pinouts")
    return matches[0]


def _citation_check(ids: list[str], parts: set[str], bundles: dict[str, EvidenceBundle],
                    audit: _Audit, claims: list[ClaimSpec]) -> None:
    for key in ids:
        hits = [(mpn, e) for mpn in parts if mpn in bundles
                for e in bundles[mpn].parameters if e.evidence_id == key]
        if not hits:
            if any(e.evidence_id == key for b in bundles.values() for e in b.parameters):
                audit.fail(key, f"{key}: cited evidence belongs to a different MPN")
            else:
                audit.missing(", ".join(sorted(parts)) or "module", key, f"Unresolved citation {key}",
                              "Supply the cited evidence with exact part attribution.")
        for mpn, ev in hits:
            if reason := variant_problem(ev, mpn):
                audit.fail(key, reason)
            elif reason := guarantee_problem(ev):
                audit.missing(mpn, ev.parameter, f"{key}: {reason}", "Supply a production guarantee.")
            else:
                relevant = [cl for cl in claims if cl.mpn == mpn and cl.parameter == ev.parameter]
                same_bound = [cl for cl in relevant if cl.required_qualifier == ev.qualifier]
                for cl in same_bound or relevant:
                    audit.add(evaluate_claim(cl, [ev]))


def _remap(ir: CircuitIR, c: ComponentIR, mapping: dict[str, str], assignments: dict[str, str],
           audit: _Audit) -> None:
    # Start with electrical identities on the old pads, not their list order.
    old_nets, _ = connections(ir)
    old = {p.pin_name: p for p in c.pins.values()}
    for name, pad in c.pin_map.items():
        old.setdefault(name, c.pins.get(pad) or PinDefinition(pad, name))
    for net_ir in ir.nets.values():
        for node in net_ir.nodes:
            if node.refdes == c.refdes and node.pin_name:
                old.setdefault(node.pin_name, PinDefinition(node.pad_number, node.pin_name))
    if not mapping or len(set(mapping.values())) != len(mapping):
        audit.fail(c.refdes, f"{c.refdes}: expected a complete one-to-one pin mapping")
        return
    if any((c.refdes, p.pin_number) in old_nets and name not in mapping for name, p in old.items()):
        audit.fail(c.refdes, f"{c.refdes}: remap discards a connected pin")
        return
    if any(ref == c.refdes and not any(p.pin_number == pad for p in old.values())
           for ref, pad in old_nets):
        audit.fail(c.refdes, f"{c.refdes}: baseline connectivity lacks logical pin identities")
        return
    by_pad: dict[str, str] = {}
    for key, net in assignments.items():
        pad = mapping.get(key, key)
        if pad not in mapping.values() or (pad in by_pad and by_pad[pad] != net):
            audit.fail(c.refdes, f"{c.refdes}: invalid net assignment {key} -> {net}")
            return
        by_pad[pad] = net
    for net_ir in ir.nets.values():
        net_ir.nodes = [n for n in net_ir.nodes if n.refdes != c.refdes]
    pins: dict[str, PinDefinition] = {}
    for name, pad in mapping.items():
        prev = old.get(name)
        net = by_pad.get(pad, old_nets.get((c.refdes, prev.pin_number)) if prev else None)
        pins[pad] = (replace(prev, pin_number=pad, pin_name=name, net=net) if prev
                     else PinDefinition(pad, name, net=net))
        if net is not None and net in ir.nets:
            ir.nets[net].nodes.append(NetNode(c.refdes, pad, name))
    c.pin_map, c.pins = dict(mapping), pins


def _module(ir: CircuitIR, op: AddModuleInterface, audit: _Audit) -> None:
    if (any(m.module_id == op.module_id for m in ir.modules)
        or any(c.refdes in ir.components for c in op.new_components)
        or any(n.name in ir.nets for n in op.new_nets)
        or {r.rail_name for r in ir.power_rails} & {r.rail_name for r in op.power_rails}):
        audit.fail(op.module_id, f"{op.module_id}: module addition collides with existing objects")
        return
    ir.components.update({c.refdes: deepcopy(c) for c in op.new_components})
    ir.nets.update({n.name: deepcopy(n) for n in op.new_nets})
    for name, nodes in op.net_connections.items():
        if name not in ir.nets:
            audit.fail(op.module_id, f"{op.module_id}: connection to undeclared net {name}")
            continue
        for node in nodes:
            current = ir.nets[name].nodes
            if not any((n.refdes, n.pad_number) == (node.refdes, node.pad_number) for n in current):
                current.append(deepcopy(node))
    ir.power_rails.extend(deepcopy(op.power_rails))
    ir.modules.append(ModuleInterfaceContract(op.module_id, op.interface_type,
                                              [c.refdes for c in op.new_components]))


def _replacement_claims(ir: CircuitIR, c: ComponentIR, provided: list[ClaimSpec],
                        audit: _Audit) -> list[ClaimSpec]:
    # Ratings carried by an ECO are assertions to prove, not trusted model inputs.
    limits = {"dropout_mv": (Qualifier.MAX, "mV"), "iout_max_a": (Qualifier.MIN, "A"),
              "vbus_max_v": (Qualifier.MIN, "V"), "vin_max_v": (Qualifier.MIN, "V"),
              "eff_capacitance_uf": (Qualifier.MIN, "uF"), "temp_rise_c": (Qualifier.MAX, "C"),
              "voltage_rating_v": (Qualifier.MIN, "V"), "tolerance_pct": (Qualifier.MAX, "%"),
              "ripple_mv": (Qualifier.MAX, "mV"), "overshoot_mv": (Qualifier.MAX, "mV")}
    pads, _ = connections(ir)
    conditions = [OperatingConditions(temp_c=(r.temp_min_c, r.temp_max_c),
                  vin_v=(r.vin_min_v, r.vin_max_v), iout_a=r.iout_max_a, freq_hz=r.freq_hz)
                  for r in ir.power_rails if _regulates(c, pads, r.rail_name, ir)]
    claims: list[ClaimSpec] = []
    for parameter, value in c.ratings.items():
        relevant = [cl for cl in provided if cl.mpn == c.mpn and cl.parameter == parameter
                    and cl.target_refdes in ("", c.refdes)]
        if type(value) not in (int, float) or (parameter not in limits and not relevant):
            audit.missing(c.mpn, parameter, f"Unspecified bound or unit for ECO rating {parameter}",
                          "Provide a numeric rating and a ClaimSpec defining its guaranteed bound and unit.")
            continue
        q, unit = limits[parameter] if parameter in limits else (relevant[0].required_qualifier, relevant[0].unit)
        for cond in conditions + [cl.required_conditions for cl in relevant] or [OperatingConditions()]:
            claims.append(ClaimSpec(f"{c.refdes}:rating:{parameter}", c.mpn, parameter, q, value,
                                    "<=" if q == Qualifier.MAX else ">=", cond, unit, c.refdes))
    return claims


def _passive(ir: CircuitIR, c: ComponentIR, op: UpdatePassive, audit: _Audit,
             provided: list[ClaimSpec]) -> list[ClaimSpec]:
    c.value = op.new_value
    if op.new_lcsc_part:
        if op.new_lcsc_part != c.lcsc_part:
            # The operation has no replacement MPN or LCSC-to-MPN attribution field.
            audit.missing(c.refdes, "lcsc_mpn", f"Cannot bind {op.new_lcsc_part} to {c.mpn}",
                          "Use a ReplacePart operation with the exact MPN and package evidence.")
        c.lcsc_part = op.new_lcsc_part
    if op.new_package:
        c.package = op.new_package
    pads, _ = connections(ir)
    rails = [r for r in ir.power_rails if any(ref == c.refdes and n == r.rail_name
             for (ref, _), n in pads.items())]
    bias = max([abs(op.dc_bias_v or 0), *(r.vout_nom_v * (1+r.vout_tol_pct/100) for r in rails)])
    if op.voltage_rating_v is not None and op.voltage_rating_v < bias:
        audit.fail(c.refdes, f"{c.refdes}: voltage rating {op.voltage_rating_v} V below {bias:g} V")
    conditions = OperatingConditions(
        temp_c=(min(r.temp_min_c for r in rails), max(r.temp_max_c for r in rails)) if rails else None,
        dc_bias_v=bias if op.dc_bias_v is not None or rails else None,
        freq_hz=(min(fs), max(fs)) if (fs := [r.freq_hz for r in rails if r.freq_hz]) else None,
    )
    claims: list[ClaimSpec] = []
    def require(parameter: str, q: Qualifier, value: float, unit: str, cond: OperatingConditions) -> None:
        claims.append(ClaimSpec(f"{c.refdes}:{parameter}", c.mpn, parameter, q, value,
                                ">=" if q is Qualifier.MIN else "<=", cond, unit, c.refdes))

    if op.voltage_rating_v is not None or bias:
        require("voltage_rating_v", Qualifier.MIN, max(op.voltage_rating_v or 0, bias), "V",
                OperatingConditions(temp_c=conditions.temp_c))
    if op.tolerance_pct is not None:
        require("tolerance_pct", Qualifier.MAX, op.tolerance_pct, "%", OperatingConditions(temp_c=conditions.temp_c))
    if op.derated_value is not None:
        factors = {"uF": 1.0, "nF": 0.001, "pF": 0.000001, "F": 1e6}
        if (unit := op.unit or "uF") in factors:
            require("eff_capacitance_uf", Qualifier.MIN, op.derated_value * factors[unit], "uF", conditions)
        else:
            audit.missing(c.refdes, "derated_value", f"Unsupported capacitance unit {unit}",
                          "Specify the minimum effective capacitance in uF.")
    elif c.refdes.upper().startswith("C") and not any(
            cl.mpn == c.mpn and cl.parameter == "eff_capacitance_uf"
            and cl.target_refdes in ("", c.refdes) for cl in provided):
        audit.missing(c.refdes, "eff_capacitance_uf", "No minimum effective capacitance specified",
                      "Specify minimum capacitance at operating DC bias and temperature.")
    for name in ("tolerance_pct", "voltage_rating_v", "dc_bias_v", "derated_value"):
        if (value := getattr(op, name)) is not None:
            c.ratings[name] = value
    return claims


def _placement(c: ComponentIR, table: DatasheetPackageTable, ir: CircuitIR, audit: _Audit) -> None:
    physical = {num: p.pin_name for num, p in c.pins.items()}
    audit.add(check_pin1_and_chirality(c.refdes, c.mpn, c.layer, c.rotation_deg, c.pin_1_quadrant,
                                       c.chirality, table, placed_pin_map=c.pin_map or physical or None))
    if physical and physical != {p.pin_number: p.pin_name for p in table.pins}:
        audit.fail(c.refdes, f"{c.refdes}: physical pin definitions disagree with datasheet")
    pads, _ = connections(ir)
    grounds = _ground_pads(c)
    for p in table.pins:
        net = pads.get((c.refdes, p.pin_number))
        if net and (((datasheet_ground_pin(p) or p.pin_number in grounds) and not is_ground(net)) or
                    (p.pin_name.upper() in _POWER and is_ground(net))):
            audit.fail(c.refdes, f"{c.refdes}.{p.pin_number}: {p.pin_name} connected to {net}")


def _footprint_names_package(footprint: str, package: str) -> bool:
    # Match a whole package token, never e.g. SOT-23 inside SOT-23-5.
    def normalized(value: str) -> str:
        return re.sub(r"[^A-Z0-9]", "", value.upper())
    return normalized(package) in {normalized(token) for token in re.split(r"[:_/ ]+", footprint)}


def _electrical_digest(ir: CircuitIR) -> str:
    # Pin.net and NetIR.nodes can both encode a connection. Compare the physical
    # incidence relation once, independent of serialization and node list order.
    pads, _ = connections(ir)
    nets = {name: replace(net, nodes=[]) for name, net in ir.nets.items()}
    for (ref, pad), net in sorted(pads.items()):
        if net not in nets:
            nets[net] = NetIR(net)
        nets[net].nodes.append(NetNode(ref, pad))
    parts = {ref: replace(c, pins={pad: replace(p, net=None) for pad, p in c.pins.items()})
             for ref, c in ir.components.items()}
    return replace(ir, nets=nets, components=parts, locked_nets=sorted(ir.locked_nets)).compute_digest()


class IndependentOracle:
    def __init__(self, *, secret_key: str | None = None, use_ngspice: bool = False) -> None:
        self.secret_key = secret_key
        self.use_ngspice = use_ngspice

    def verify(self, baseline_ir: CircuitIR, patch: EcoPatch | None = None, *,
               evidence_bundles: list[EvidenceBundle] | dict[str, EvidenceBundle] | None = None,
               claims: list[ClaimSpec] | None = None, exported_snapshot: ExportedBoardSnapshot | None = None,
               post_patch_ir: CircuitIR | None = None, secret_key: str | None = None) -> VerificationVerdict:
        baseline_digest = baseline_ir.compute_digest()
        patch_digest = patch.compute_digest() if patch else sha256_digest(
            {"noop": True, "baseline_digest": baseline_digest})
        audit = _Audit()
        if patch and (patch.baseline_digest != baseline_digest or patch.project_id != baseline_ir.project_id):
            audit.fail("baseline", "ECO baseline digest or project does not match")
            return VerificationVerdict(VerdictStatus.FAIL, baseline_digest, patch_digest,
                                       audit.checks, audit.errors)
        bundles = _bundles(evidence_bundles, audit)
        pending = list(claims or [])
        target = deepcopy(baseline_ir)
        replacements: set[str] = set()
        for op in patch.operations if patch else []:
            if isinstance(op, NeedEvidence):
                audit.needs.append(op)
                audit.checks.append(CheckRecord(op.claim_id, "eco", VerdictStatus.UNKNOWN, op.reason))
                continue
            if isinstance(op, AddModuleInterface):
                _module(target, op, audit)
                _citation_check(op.evidence_ids, {c.mpn for c in op.new_components}, bundles, audit, pending)
            else:
                c = target.components.get(op.refdes)
                if c is None:
                    audit.fail(op.refdes, f"{op.refdes}: ECO target not in board")
                    continue
                if isinstance(op, ReplacePart):
                    if op.from_mpn != c.mpn:
                        audit.fail(c.refdes, f"{c.refdes}: replacement source MPN differs from board")
                    _remap(target, c, op.pin_mapping, {}, audit)
                    c.mpn, c.package, c.footprint = op.to_mpn, op.to_package, op.to_footprint
                    c.layer, c.rotation_deg = op.layer, op.rotation_deg
                    c.pin_1_quadrant, c.chirality = op.pin_1_quadrant, op.chirality
                    c.lcsc_part, c.ratings = op.to_lcsc_part, deepcopy(op.ratings)
                    replacements.add(c.refdes)
                    pending.extend(_replacement_claims(target, c, pending, audit))
                    _citation_check(op.evidence_ids, {c.mpn}, bundles, audit, pending)
                elif isinstance(op, PinRemap):
                    if not op.preserve_locked_nets:
                        audit.fail(c.refdes, f"{c.refdes}: preserve_locked_nets must be true")
                    if any(op.pin_mapping.get(p.pin_name) != p.pin_number for p in c.pins.values()):
                        if c.mpn not in bundles or not bundles[c.mpn].package_tables:
                            audit.missing(c.mpn, "pinout", f"{c.refdes}: remap changes physical pin identities",
                                          "Provide the datasheet package table for this pin remap.")
                    _remap(target, c, op.pin_mapping, op.net_assignments, audit)
                else:
                    pending.extend(_passive(target, c, op, audit, pending))
                    _citation_check(op.evidence_ids, {c.mpn}, bundles, audit, pending)
            for error in locked_errors(baseline_ir, locked(target), connections(target)[0]):
                audit.fail("locked_nets", error)
        if post_patch_ir is not None:
            if (post_patch_ir.project_id != target.project_id or
                    _electrical_digest(post_patch_ir) != _electrical_digest(target)):
                audit.fail("post_patch_ir", "Observed post-patch IR differs from independently applied ECO")
            target = post_patch_ir
        tables: dict[str, DatasheetPackageTable] = {}
        for c in target.components.values():
            table = _table(c, bundles, audit, c.refdes in replacements)
            if table:
                tables[c.mpn] = table
                _placement(c, table, target, audit)
                if c.refdes in replacements:
                    # Package tables contain no footprint library ID. Only accept
                    # self-identifying footprint names, never assume opaque IDs match.
                    if not _footprint_names_package(c.footprint, table.package):
                        audit.missing(c.refdes, "footprint", f"{c.footprint} not bound to {table.package}",
                                      "Provide a footprint identified by the datasheet package.")
        for claim in pending:
            if claim.target_refdes and (claim.target_refdes not in target.components or
                    target.components[claim.target_refdes].mpn != claim.mpn):
                audit.fail(claim.claim_id, f"Claim target {claim.target_refdes} does not carry {claim.mpn}")
            items = bundles[claim.mpn].parameters if claim.mpn in bundles else []
            audit.add(evaluate_claim(claim, items))
        audit.add(check_typec_cc_invariants(target))
        audit.add(check_regulator_port_invariants(target))
        audit.add(check_io_voltage_compatibility(target))
        audit.add(check_interface_direction_invariants(target))
        if exported_snapshot is not None:
            audit.add(check_locked_nets_invariance(baseline_ir, exported_snapshot))
            audit.add(check_cold_reopen_netlist_consistency(target, exported_snapshot, tables))
            audit.add(check_typec_cc_invariants(target, exported_snapshot))
            audit.add(check_regulator_port_invariants(target, exported_snapshot))
            audit.add(check_io_voltage_compatibility(target, exported_snapshot))
            audit.add(check_interface_direction_invariants(target, exported_snapshot))
            for row in exported_snapshot.bom:
                if table := _table(row, bundles, audit, False):
                    audit.add(check_pin1_and_chirality(row.refdes, row.mpn, row.layer, row.rotation_deg,
                              row.pin_1_quadrant, row.chirality, table, exported_netlist=exported_snapshot.netlist))
        if target.power_rails:
            audit.add(verify_power_rails(target, bundles, use_ngspice=self.use_ngspice))
        status = VerdictStatus.FAIL if audit.errors else VerdictStatus.UNKNOWN if audit.needs else VerdictStatus.PASS
        key = self.secret_key if secret_key is None else secret_key
        token = None
        if status is VerdictStatus.PASS:
            try:
                token = issue_release_token(baseline_digest, patch_digest, secret_key=key)
            except ValueError as exc:
                audit.missing("oracle", "release_key", str(exc), "Configure the trusted oracle signing key.")
                status = VerdictStatus.UNKNOWN
        return VerificationVerdict(status, baseline_digest, patch_digest, audit.checks, audit.errors,
                                   audit.needs, token, secret_key=key)
