"""Case 4: forward-synthesize and independently verify an MCU sensor board."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile

from circuitguard.contracts import VerdictStatus
from circuitguard.design_modules import (
    PARTS_BY_LCSC,
    BoardDesignRequest,
    BoardSynthesizer,
    compute_bom_cost_metrics,
    export_bundle,
    verify_live_eda_delivery,
    verify_power_rail,
)
from circuitguard.ir import (
    CircuitIR,
    ComponentIR,
    ModuleInterfaceContract,
    NetIR,
    NetNode,
    PinDefinition,
    PinDirection,
    PowerRailSpec,
)
from circuitguard.oracle_verifier import (
    IndependentOracle,
    check_regulator_port_invariants,
    check_typec_cc_invariants,
)
from circuitguard.oracle_verifier.topology import connections

CASE_DIR = Path(__file__).resolve().parent
DEFAULT_SECRET_KEY = "circuitguard-example-key"


def _direction(role: str) -> PinDirection:
    if role.upper() in {"GND", "VSS", "AGND", "DGND"}:
        return PinDirection.GROUND
    if role.upper() in {"VIN", "IN", "VDD", "VBUS", "VCC"}:
        return PinDirection.POWER_IN
    if role.upper() in {"VOUT", "OUT", "SW"}:
        return PinDirection.POWER_OUT
    if role.upper() in {"NC", "N/C"}:
        return PinDirection.NC
    return PinDirection.BIDIR


def _to_circuit_ir(design) -> CircuitIR:
    raw = design.circuit_ir
    by_pad = {(row["refdes"], row["pad_number"]): row["net"]
              for row in raw["pin_connections"]}
    components = {}
    for item in raw["components"]:
        pinout = dict(item["pinout"])
        pin_map = {role: pad for pad, role in pinout.items()}
        for pad, role in pinout.items():
            if role in {"USB_CC1", "USB_CC2"}:
                pin_map[role.removeprefix("USB_")] = pad
        part = PARTS_BY_LCSC[item["lcsc_part"]]
        components[item["refdes"]] = ComponentIR(
            refdes=item["refdes"],
            mpn=item["mpn"],
            lcsc_part=item["lcsc_part"],
            lcsc_tier=item["part_tier"],
            footprint=item["package"],
            package=item["package"],
            pins={pad: PinDefinition(pad, role, _direction(role), by_pad.get((item["refdes"], pad)))
                  for pad, role in pinout.items()},
            pin_map=pin_map,
            value=item.get("value"),
            ratings={"vin_max_v": part.vin_max_v, "iout_max_a": part.iout_max_a,
                     "voltage_rating_v": part.voltage_rating_v},
            attributes={"category": item["category"]},
        )
    nets = {}
    for row in raw["pin_connections"]:
        net = nets.setdefault(row["net"], NetIR(row["net"], row["net"] in raw["locked_nets"]))
        node = NetNode(row["refdes"], row["pad_number"])
        if not any((old.refdes, old.pad_number) == (node.refdes, node.pad_number) for old in net.nodes):
            net.nodes.append(node)
    request = design.request
    return CircuitIR(
        project_id=request.project_name,
        board_name=request.project_name,
        components=components,
        nets=nets,
        locked_nets=list(raw["locked_nets"]),
        power_rails=[PowerRailSpec(
            "VCC_3V3", request.vin_v * 0.95, request.vin_v, request.vin_v * 1.05,
            request.vout_v, iout_max_a=request.max_load_a,
        )],
        modules=[ModuleInterfaceContract(item["module_id"], item["title"], list(item["refdes"]))
                 for item in raw["modules"]],
    )


def run_case(
    output_dir=None,
    secret_key: str | None = DEFAULT_SECRET_KEY,
    *,
    live_eda: bool = False,
    cold_reopen_runs: int = 10,
    autoroute: bool = True,
    eda_exporter=None,
) -> dict:
    request = BoardDesignRequest(**json.loads((CASE_DIR / "design_request.json").read_text(encoding="utf-8")))
    design = BoardSynthesizer().synthesize(request)
    bom_metrics = compute_bom_cost_metrics(design.bom)
    power = verify_power_rail(design)
    if not power.pass_criteria.get("passed"):
        raise RuntimeError(f"power rail failed: {power.pass_criteria}")
    out = Path(output_dir) if output_dir else Path(tempfile.mkdtemp(prefix="cg-case4-"))
    exporter = None
    if live_eda:
        exporter = eda_exporter
        if exporter is None:
            from circuitguard.eda import build_eda_exporter_callback
            exporter = build_eda_exporter_callback(
                cold_reopen_runs=cold_reopen_runs, autoroute=autoroute,
            )
    paths = export_bundle(design, out, eda_exporter=exporter)
    required = {"circuit_ir", "placement_contract", "bom", "cpl", "project_manifest"}
    if not required <= paths.keys() or not all(paths[key].exists() for key in required):
        raise RuntimeError("export bundle is incomplete")
    verification = None
    if live_eda:
        report = json.loads(paths["live_export_report"].read_text(encoding="utf-8"))
        verification = verify_live_eda_delivery(
            design, report, output_dir=out, require_pcb_metrics=(eda_exporter is None),
        )

    ir = _to_circuit_ir(design)
    cc_status, _, cc_errors = check_typec_cc_invariants(ir)
    regulator_status, _, regulator_errors = check_regulator_port_invariants(ir)
    topology_ir = CircuitIR.from_dict(ir.to_dict())
    topology_ir.power_rails = []
    verdict = IndependentOracle(secret_key=secret_key).verify(topology_ir, secret_key=secret_key)
    if (cc_status is not VerdictStatus.PASS or regulator_status is not VerdictStatus.PASS
            or verdict.status is not VerdictStatus.PASS):
        raise RuntimeError(f"topology verification failed: {cc_errors} {regulator_errors} {verdict.violations}")

    pads, _ = connections(ir)
    cc_nets = []
    for name in ("CC1", "CC2"):
        pad = ir.components["J1"].pin_map[name]
        cc_nets.append(pads[("J1", pad)])
    sinks = []
    for net in cc_nets:
        matches = [ref for ref, comp in ir.components.items()
                   if ref.startswith("R") and comp.value == "5.1k"
                   and net in {value for (owner, _), value in pads.items() if owner == ref}
                   and "GND" in {value for (owner, _), value in pads.items() if owner == ref}]
        if len(matches) != 1:
            raise RuntimeError(f"{net} does not have exactly one independent 5.1k GND sink")
        sinks.append(matches[0])
    if len(set(cc_nets)) != 2 or len(set(sinks)) != 2:
        raise RuntimeError("CC1/CC2 sinks are not independent")
    if not all(item["passed"] and item["distance_mm"] <= 3.0
               for item in design.placement_contract.decoupling_constraints):
        raise RuntimeError("decoupling distance exceeds 3.0 mm")

    basic = sum(row["part_tier"] == "BASIC" for row in design.bom)
    extended = sum(row["part_tier"] == "EXTENDED" for row in design.bom)
    result = {
        "case": "case4_mcu_sensor_board_forward_design",
        "status": verification.error_code if verification and not verification.passed else (
            "live_eda_delivered" if verification else "metadata_only"
        ),
        "delivered": bool(verification and verification.delivered),
        "oracle_status": verdict.status.value,
        "power_rail_pass": bool(power.pass_criteria.get("passed")),
        "basic_parts_count": basic,
        "extended_parts_count": extended,
        "feeder_fee_usd": round(sum(row["feeder_fee_usd"] for row in design.bom), 2),
        "cc_nets": cc_nets,
        "cc_sink_resistors": sinks,
        "decoupling_count": len(design.placement_contract.decoupling_constraints),
        "output_dir": str(out),
        "exported_files": {name: str(path) for name, path in paths.items()},
        "bom_metrics": bom_metrics,
        **bom_metrics,
    }
    if verification is not None:
        result["live_eda_verification"] = verification.to_dict()
        result["pcb_metrics"] = verification.pcb_metrics
    return result


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir")
    parser.add_argument("--live-eda", action="store_true")
    parser.add_argument("--cold-reopen-runs", type=_positive_int, default=10)
    parser.add_argument("--no-autoroute", action="store_true")
    args = parser.parse_args()
    result = run_case(
        args.output_dir, live_eda=args.live_eda,
        cold_reopen_runs=args.cold_reopen_runs, autoroute=not args.no_autoroute,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    raise SystemExit(2 if args.live_eda and not result["delivered"] else 0)
