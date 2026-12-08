"""Command-line orchestration for CircuitGuard verification and design flows."""

from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import fields
import importlib
import inspect
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable

from circuitguard.bench import (
    CallableAdapter,
    ClaudeCliAdapter,
    CodexCliAdapter,
    CORRECTED_V03_SUITE,
    COUNTERFACTUAL_OOD_V04_SUITE,
    FROZEN_GOLDEN_SUITE,
    OpenAICompatAdapter,
    run_vendor_benchmark,
    VendorBenchmarkTarget,
)
from circuitguard.contracts import (
    EvidenceBundle,
    ExportedBoardSnapshot,
    VerdictStatus,
    verify_release_token,
)
from circuitguard.dfm import DfmRepairEngine, DfmScanner, JsonBoardMutationExecutor
from circuitguard.design_modules import (
    PARTS_BY_LCSC,
    PARTS_BY_MPN,
    BoardDesignRequest,
    BoardSynthesizer,
    BasicPartsSolver,
    export_bundle,
    verify_live_eda_delivery,
    verify_power_rail,
)
from circuitguard.ir import (
    AddModuleInterface,
    CircuitIR,
    ComponentIR,
    EcoPatch,
    Layer,
    ModuleInterfaceContract,
    NeedEvidence,
    NetIR,
    NetNode,
    PinDefinition,
    PinDirection,
    PinRemap,
    PowerRailSpec,
    ReplacePart,
    UpdatePassive,
)
from circuitguard.oracle_verifier import IndependentOracle
from circuitguard.oracle_verifier.topology import connections


def _optional_module(name: str):
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


def _read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _write_json(path: str | Path, value: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _load_ir(path: str | Path) -> CircuitIR:
    return CircuitIR.from_json(Path(path).read_text(encoding="utf-8"))


def _load_evidence(path: str | Path | None) -> list[EvidenceBundle] | None:
    if path is None:
        return None
    data = _read_json(path)
    if isinstance(data, dict) and "bundles" in data:
        data = data["bundles"]
    items = data if isinstance(data, list) else [data]
    return [EvidenceBundle.from_dict(item) for item in items]


def _load_snapshot(path: str | Path | None) -> ExportedBoardSnapshot | None:
    if path is None:
        return None
    return ExportedBoardSnapshot.from_json(Path(path).read_text(encoding="utf-8"))


def _verdict_payload(verdict, *, mutated: bool = False, fail_closed: bool = False) -> dict[str, Any]:
    if fail_closed:
        return {
            "status": verdict.status.value,
            "violations": list(verdict.violations),
            "need_evidence": [item.to_dict() for item in verdict.need_evidence],
            "release_token": None,
            "mutated": False,
        }
    payload = verdict.to_dict()
    payload["mutated"] = mutated
    return payload


def _print_json(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def _format_error(exc: Exception, output_format: str | None) -> None:
    payload = {"error": f"{type(exc).__name__}: {exc}"}
    if output_format == "json":
        _print_json(payload)
    else:
        print(f"error: {payload['error']}", file=sys.stderr)


def _summary_from_ir(ir: CircuitIR, source: str) -> dict[str, Any]:
    tiers = [component.lcsc_tier for component in ir.components.values()]
    return {
        "source": source,
        "project_id": ir.project_id,
        "board_name": ir.board_name,
        "revision": ir.revision,
        "components_count": len(ir.components),
        "nets_count": len(ir.nets),
        "locked_nets": list(ir.locked_nets),
        "power_rails": [rail.rail_name for rail in ir.power_rails],
        "modules_count": len(ir.modules),
        "modules": [module.module_id for module in ir.modules],
        "basic_parts_count": tiers.count("BASIC"),
        "extended_parts_count": tiers.count("EXTENDED"),
        "digest": ir.compute_digest(),
    }


def _summary_from_mapping(data: dict[str, Any], source: str) -> dict[str, Any]:
    components = data.get("components", [])
    if isinstance(components, dict):
        components = list(components.values())
    if not isinstance(components, list):
        components = []
    tiers = [str(item.get("part_tier", item.get("lcsc_tier", "UNKNOWN"))).upper()
             if isinstance(item, dict) else "UNKNOWN" for item in components]
    modules = data.get("modules", [])
    rails = data.get("power_rails", [])
    if isinstance(rails, list):
        rail_names = [item.get("rail_name", item.get("name", "")) if isinstance(item, dict) else str(item)
                      for item in rails]
    elif isinstance(rails, dict):
        rail_names = list(rails)
    else:
        rail_names = []
    return {
        "source": source,
        "project_id": data.get("project_id", data.get("project_name", "")),
        "board_name": data.get("board_name", data.get("project_name", "")),
        "revision": data.get("revision", data.get("schema_version", "")),
        "components_count": len(components),
        "nets_count": len(data.get("nets", [])),
        "locked_nets": list(data.get("locked_nets", [])),
        "power_rails": rail_names,
        "modules_count": len(modules),
        "modules": [item.get("module_id", "") if isinstance(item, dict) else str(item)
                    for item in modules],
        "basic_parts_count": tiers.count("BASIC"),
        "extended_parts_count": tiers.count("EXTENDED"),
    }


def _inspect_target(target: str | Path) -> dict[str, Any]:
    path = Path(target)
    if path.is_dir():
        for name in ("circuit_ir.json", "baseline_ir.json", "board_snapshot.json", "design_request.json"):
            candidate = path / name
            if candidate.exists():
                return _inspect_target(candidate)
        raise FileNotFoundError(f"no inspectable CircuitGuard JSON found in {path}")

    eda = _optional_module("circuitguard.eda") if path.suffix.lower() == ".eprj3" else None
    if eda is not None:
        for name in ("inspect_project", "inspect", "load_project"):
            callback = getattr(eda, name, None)
            if callable(callback):
                result = callback(str(path))
                if isinstance(result, CircuitIR):
                    return _summary_from_ir(result, str(path))
                if isinstance(result, dict):
                    if {"project_id", "board_name", "components", "nets"} <= result.keys():
                        try:
                            return _summary_from_ir(CircuitIR.from_dict(result), str(path))
                        except (TypeError, ValueError):
                            pass
                    return _summary_from_mapping(result, str(path))
                if isinstance(result, (str, Path)) and Path(result).exists():
                    return _inspect_target(result)

    data = _read_json(path)
    if isinstance(data, dict) and isinstance(data.get("circuit_ir"), str):
        referenced = path.parent / data["circuit_ir"]
        if referenced.exists():
            return _inspect_target(referenced)
    if isinstance(data, dict) and {"project_id", "board_name"} <= data.keys():
        try:
            return _summary_from_ir(CircuitIR.from_dict(data), str(path))
        except (TypeError, ValueError):
            pass
    if isinstance(data, dict):
        return _summary_from_mapping(data, str(path))
    raise ValueError(f"{path} does not contain a CircuitGuard JSON object")


def _cmd_inspect(args: argparse.Namespace) -> int:
    summary = _inspect_target(args.target)
    if args.format == "json":
        _print_json(summary)
    else:
        print(f"Project: {summary['project_id'] or '(unnamed)'} [{summary['source']}]")
        print(f"Components: {summary['components_count']} "
              f"(Basic {summary['basic_parts_count']}, Extended {summary['extended_parts_count']})")
        print(f"Nets: {summary['nets_count']}; locked: {', '.join(summary['locked_nets']) or 'none'}")
        print(f"Power rails: {', '.join(summary['power_rails']) or 'none'}")
        print(f"Modules: {summary['modules_count']}"
              + (f" ({', '.join(summary['modules'])})" if summary["modules"] else ""))
    return 0


def _remap_component(ir: CircuitIR, component: ComponentIR, mapping: dict[str, str],
                     assignments: dict[str, str]) -> None:
    old_nets, _ = connections(ir)
    old = {pin.pin_name: pin for pin in component.pins.values()}
    for name, pad in component.pin_map.items():
        old.setdefault(name, component.pins.get(pad) or PinDefinition(pad, name))
    for net in ir.nets.values():
        for node in net.nodes:
            if node.refdes == component.refdes and node.pin_name:
                old.setdefault(node.pin_name, PinDefinition(node.pad_number, node.pin_name))
    if not mapping or len(set(mapping.values())) != len(mapping):
        raise ValueError(f"{component.refdes}: expected a complete one-to-one pin mapping")
    by_pad: dict[str, str] = {}
    for name, net in assignments.items():
        pad = mapping.get(name, name)
        if pad not in mapping.values() or (pad in by_pad and by_pad[pad] != net):
            raise ValueError(f"{component.refdes}: invalid net assignment {name} -> {net}")
        by_pad[pad] = net
    for net in ir.nets.values():
        net.nodes = [node for node in net.nodes if node.refdes != component.refdes]
    pins: dict[str, PinDefinition] = {}
    for name, pad in mapping.items():
        previous = old.get(name)
        net = by_pad.get(pad, old_nets.get((component.refdes, previous.pin_number)) if previous else None)
        pins[pad] = (PinDefinition(pad, name, previous.direction if previous else PinDirection.BIDIR,
                                  net, previous.voltage_max_v if previous else None,
                                  previous.required if previous else True)
                     if previous else PinDefinition(pad, name, net=net))
        if net is not None and net in ir.nets:
            ir.nets[net].nodes.append(NetNode(component.refdes, pad, name))
    component.pin_map = dict(mapping)
    component.pins = pins


def _apply_eco(baseline: CircuitIR, patch: EcoPatch) -> CircuitIR:
    ir = deepcopy(baseline)
    for operation in patch.operations:
        if isinstance(operation, NeedEvidence):
            continue
        if isinstance(operation, AddModuleInterface):
            ir.components.update({item.refdes: deepcopy(item) for item in operation.new_components})
            ir.nets.update({item.name: deepcopy(item) for item in operation.new_nets})
            for name, nodes in operation.net_connections.items():
                current = ir.nets[name].nodes
                for node in nodes:
                    if not any((item.refdes, item.pad_number) == (node.refdes, node.pad_number)
                               for item in current):
                        current.append(deepcopy(node))
            ir.power_rails.extend(deepcopy(operation.power_rails))
            ir.modules.append(ModuleInterfaceContract(
                operation.module_id, operation.interface_type,
                [item.refdes for item in operation.new_components],
            ))
            continue
        component = ir.components[operation.refdes]
        if isinstance(operation, ReplacePart):
            _remap_component(ir, component, operation.pin_mapping, {})
            component.mpn = operation.to_mpn
            component.package = operation.to_package
            component.footprint = operation.to_footprint
            component.layer = operation.layer
            component.rotation_deg = operation.rotation_deg
            component.pin_1_quadrant = operation.pin_1_quadrant
            component.chirality = operation.chirality
            component.lcsc_part = operation.to_lcsc_part
            component.ratings = deepcopy(operation.ratings)
        elif isinstance(operation, PinRemap):
            _remap_component(ir, component, operation.pin_mapping, operation.net_assignments)
        elif isinstance(operation, UpdatePassive):
            component.value = operation.new_value
            if operation.new_lcsc_part is not None:
                component.lcsc_part = operation.new_lcsc_part
            if operation.new_package is not None:
                component.package = operation.new_package
            for name in ("tolerance_pct", "voltage_rating_v", "dc_bias_v", "derated_value"):
                value = getattr(operation, name)
                if value is not None:
                    component.ratings[name] = value
    return ir


def _executor_callback():
    module = _optional_module("circuitguard.executor")
    if module is None:
        return None
    for name in ("apply_eco", "execute_eco", "apply_patch"):
        callback = getattr(module, name, None)
        if callable(callback):
            return callback
    return None


def _invoke_optional(callback: Callable, *args: Any, **kwargs: Any) -> Any:
    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError):
        return callback(*args, **kwargs)
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD
           for parameter in signature.parameters.values()):
        return callback(*args, **kwargs)
    accepted = {name: value for name, value in kwargs.items() if name in signature.parameters}
    return callback(*args, **accepted)


def _cmd_eco(args: argparse.Namespace) -> int:
    baseline = _load_ir(args.baseline)
    patch = EcoPatch.from_dict(_read_json(args.patch))
    evidence = _load_evidence(args.evidence)
    snapshot = _load_snapshot(args.snapshot)
    oracle = IndependentOracle(secret_key=args.secret_key)
    verdict = oracle.verify(
        baseline,
        patch,
        evidence_bundles=evidence,
        exported_snapshot=snapshot,
        secret_key=args.secret_key,
    )
    if verdict.status is not VerdictStatus.PASS:
        payload = _verdict_payload(verdict, fail_closed=True)
        if args.format == "json":
            _print_json(payload)
        else:
            print(f"ECO {verdict.status.value}: no files mutated")
            for violation in verdict.violations:
                print(f"  violation: {violation}")
            for need in verdict.need_evidence:
                print(f"  need evidence: {need.claim_id}: {need.reason}")
        return 2

    valid_token, reason = verify_release_token(
        verdict.release_token,
        baseline.compute_digest(),
        patch.compute_digest(),
        secret_key=args.secret_key,
    )
    if not valid_token:
        raise ValueError(f"release token verification failed: {reason}")

    mutated = False
    output_paths: dict[str, str] = {}
    reopen_summary: dict[str, Any] = {
        "requested_reopen_count": args.reopen_count,
        "snapshot_reopen_count": snapshot.reopen_count if snapshot else None,
        "consistent": snapshot is None or snapshot.reopen_count == args.reopen_count,
        "cold_reopen_verified": snapshot is not None,
    }
    if args.apply:
        if snapshot is not None and snapshot.reopen_count != args.reopen_count:
            raise ValueError(
                f"snapshot reopen count {snapshot.reopen_count} != requested {args.reopen_count}"
            )
        post_patch = _apply_eco(baseline, patch)
        confirmation = oracle.verify(
            baseline,
            patch,
            evidence_bundles=evidence,
            exported_snapshot=snapshot,
            post_patch_ir=post_patch,
            secret_key=args.secret_key,
        )
        if confirmation.status is not VerdictStatus.PASS:
            payload = _verdict_payload(confirmation, fail_closed=True)
            if args.format == "json":
                _print_json(payload)
            else:
                print(f"ECO application vetoed ({confirmation.status.value}): no files mutated")
                for violation in confirmation.violations:
                    print(f"  violation: {violation}")
            return 2

        out = Path(args.out)
        target_eprj3 = (
            Path(args.baseline).suffix.lower() == ".eprj3"
            or str(patch.metadata.get("target_eprj3", "")).lower().endswith(".eprj3")
        )
        executor = _executor_callback() if target_eprj3 else None
        if executor is not None:
            result = _invoke_optional(
                executor,
                baseline,
                patch,
                post_patch_ir=post_patch,
                release_token=verdict.release_token,
                output_dir=str(out),
                secret_key=args.secret_key,
            )
            if getattr(result, "success", None) is False:
                message = str(getattr(result, "error", None) or "ECO executor rejected the mutation")
                if args.format == "json":
                    _print_json({"error": message, "mutated": False})
                else:
                    print(f"ECO application failed: {message}; no output files written", file=sys.stderr)
                return 2
        out.mkdir(parents=True, exist_ok=True)
        post_path = out / "post_patch_ir.json"
        verdict_path = out / "verdict.json"
        token_path = out / "release_token.json"
        reopen_path = out / "reopen_count_summary.json"
        _write_json(post_path, post_patch.to_dict())
        written_verdict = _verdict_payload(verdict, mutated=True)
        written_verdict["reopen_count"] = reopen_summary
        _write_json(verdict_path, written_verdict)
        _write_json(token_path, verdict.release_token.to_dict())
        _write_json(reopen_path, reopen_summary)
        output_paths = {
            "post_patch_ir": str(post_path),
            "verdict": str(verdict_path),
            "release_token": str(token_path),
            "reopen_count_summary": str(reopen_path),
        }
        mutated = True

    payload = _verdict_payload(verdict, mutated=mutated)
    payload["output_paths"] = output_paths
    payload["reopen_count"] = reopen_summary
    if args.format == "json":
        _print_json(payload)
    else:
        print(f"ECO {verdict.status.value}; mutated={mutated}")
        print(f"Release token: {verdict.release_token.token_id}")
        if snapshot is not None:
            print(f"Cold reopen: {snapshot.reopen_count}/{args.reopen_count}")
        for name, path in output_paths.items():
            print(f"{name}: {path}")
    return 0


def _request_from_args(args: argparse.Namespace) -> BoardDesignRequest:
    values: dict[str, Any] = {}
    if args.request:
        data = _read_json(args.request)
        if not isinstance(data, dict):
            raise ValueError("design request must be a JSON object")
        known = {item.name for item in fields(BoardDesignRequest)}
        values.update({key: value for key, value in data.items() if key in known})
    overrides = {
        "mcu": args.mcu,
        "power_topology": args.power,
        "interfaces": args.interfaces,
        "vin_v": args.vin,
        "ambient_temp_c": args.temp,
        "max_load_a": args.load,
        "prefer_basic_parts": args.prefer_basic,
    }
    values.update({key: value for key, value in overrides.items() if value is not None})
    return BoardDesignRequest(**values)


def _pin_direction(role: str) -> PinDirection:
    upper = role.upper()
    if upper in {"GND", "VSS", "AGND", "DGND", "PGND"}:
        return PinDirection.GROUND
    if upper in {"VIN", "IN", "VDD", "VBUS", "VCC"}:
        return PinDirection.POWER_IN
    if upper in {"VOUT", "OUT", "SW"}:
        return PinDirection.POWER_OUT
    if upper in {"NC", "N/C"}:
        return PinDirection.NC
    if upper in {"SDA", "SCL", "USB_D+", "USB_D-"}:
        return PinDirection.BIDIR
    return PinDirection.BIDIR


def _synthesized_to_ir(design) -> CircuitIR:
    raw = design.circuit_ir
    connections_by_pad = {
        (row["refdes"], row["pad_number"]): row["net"]
        for row in raw.get("pin_connections", [])
    }
    components: dict[str, ComponentIR] = {}
    for item in raw["components"]:
        refdes = item["refdes"]
        part = PARTS_BY_LCSC[item["lcsc_part"]]
        pinout = dict(item["pinout"])
        pins = {
            pad: PinDefinition(
                pad,
                role,
                _pin_direction(role),
                connections_by_pad.get((refdes, pad)),
            )
            for pad, role in pinout.items()
        }
        ratings = {
            "vin_max_v": part.vin_max_v,
            "iout_max_a": part.iout_max_a,
            "voltage_rating_v": part.voltage_rating_v,
        }
        pin_map = {role: pad for pad, role in pinout.items()}
        for pad, role in pinout.items():
            if role in {"USB_CC1", "USB_CC2"}:
                pin_map[role.removeprefix("USB_")] = pad
        components[refdes] = ComponentIR(
            refdes=refdes,
            mpn=item["mpn"],
            lcsc_part=item["lcsc_part"],
            lcsc_tier=item["part_tier"],
            footprint=item["package"],
            package=item["package"],
            pins=pins,
            pin_map=pin_map,
            value=item.get("value"),
            ratings={key: value for key, value in ratings.items() if value},
            attributes={"category": item["category"]},
        )
    nets: dict[str, NetIR] = {}
    for row in raw.get("pin_connections", []):
        net = nets.setdefault(row["net"], NetIR(row["net"], row["net"] in raw.get("locked_nets", [])))
        node = NetNode(row["refdes"], row["pad_number"])
        if not any((item.refdes, item.pad_number) == (node.refdes, node.pad_number) for item in net.nodes):
            net.nodes.append(node)
    for item in raw.get("nets", []):
        net = nets.setdefault(item["name"], NetIR(item["name"], item["name"] in raw.get("locked_nets", [])))
        for pin in item.get("pins", []):
            node = NetNode(pin["refdes"], pin["pad_number"])
            if not any((existing.refdes, existing.pad_number) == (node.refdes, node.pad_number)
                       for existing in net.nodes):
                net.nodes.append(node)
    modules = [
        ModuleInterfaceContract(item["module_id"], item.get("title", ""), list(item.get("refdes", [])))
        for item in raw.get("modules", [])
    ]
    request = design.request
    rails = [PowerRailSpec(
        "VCC_3V3",
        request.vin_v * 0.95,
        request.vin_v,
        request.vin_v * 1.05,
        request.vout_v,
        iout_max_a=request.max_load_a,
        temp_min_c=-40.0,
        temp_max_c=85.0,
    )]
    return CircuitIR(
        project_id=request.project_name,
        board_name=request.project_name,
        components=components,
        nets=nets,
        locked_nets=list(raw.get("locked_nets", [])),
        power_rails=rails,
        modules=modules,
        metadata={"source": "BoardSynthesizer"},
    )


def _cmd_design(args: argparse.Namespace) -> int:
    request = _request_from_args(args)
    design = BoardSynthesizer().synthesize(request)
    power = verify_power_rail(design, use_ngspice_if_available=args.verify_rail)
    out = Path(args.out)
    exporter = None
    if args.live_eda:
        eda = _optional_module("circuitguard.eda")
        build_exporter = getattr(eda, "build_eda_exporter_callback", None)
        if not callable(build_exporter):
            raise RuntimeError("live EDA export is unavailable")
        exporter = build_exporter(
            cold_reopen_runs=args.cold_reopen_runs,
            autoroute=not args.no_autoroute,
        )
    paths = export_bundle(design, out, eda_exporter=exporter)
    live_verification = None
    if args.live_eda:
        report = _read_json(paths["live_export_report"])
        live_verification = verify_live_eda_delivery(design, report, output_dir=out)

    ir = _synthesized_to_ir(design)
    topology_ir = deepcopy(ir)
    topology_ir.power_rails = []
    topology_verdict = IndependentOracle(secret_key=args.secret_key).verify(
        topology_ir, secret_key=args.secret_key,
    )
    topology_checks = [check.to_dict() for check in topology_verdict.checks
                       if check.category == "topology"]
    basic_count = sum(row["part_tier"] == "BASIC" for row in design.bom)
    extended_count = sum(row["part_tier"] == "EXTENDED" for row in design.bom)
    payload = {
        "project_name": request.project_name,
        "mcu": request.mcu,
        "interfaces": list(request.interfaces),
        "power_topology": request.power_topology,
        "components_count": len(design.bom),
        "basic_parts_count": basic_count,
        "extended_parts_count": extended_count,
        "feeder_fee_usd": round(sum(float(row["feeder_fee_usd"]) for row in design.bom), 2),
        "power_rail_pass": bool(power.pass_criteria.get("passed")),
        "power_rail": {
            "backend": power.backend,
            "vout_min_v": power.vout_min_v,
            "vout_max_v": power.vout_max_v,
            "ripple_mv": power.ripple_mv,
            "dropout_margin_v": power.dropout_margin_v,
            "junction_temp_est_c": power.junction_temp_est_c,
        },
        "oracle_status": topology_verdict.status.value,
        "topology_checks": topology_checks,
        "exported_files": {name: str(path) for name, path in paths.items()},
        "decoupling_constraints": design.placement_contract.decoupling_constraints,
        "notes": design.notes,
        "status": "metadata_only",
        "delivered": False,
    }
    if live_verification is not None:
        payload["live_eda_verification"] = live_verification.to_dict()
        payload["delivered"] = live_verification.delivered
        payload["status"] = (
            "live_eda_delivered" if live_verification.passed
            else live_verification.error_code or "LIVE_EDA_FAILED"
        )
    if args.format == "json":
        _print_json(payload)
    else:
        print(f"Design: {payload['project_name']} ({request.mcu}, {request.power_topology})")
        print(f"Parts: {basic_count} Basic, {extended_count} Extended; "
              f"feeder fees ${payload['feeder_fee_usd']:.2f}")
        print(f"Power rail: {'PASS' if payload['power_rail_pass'] else 'FAIL'} ({power.backend})")
        print(f"Topology oracle: {payload['oracle_status']}")
        for name, path in payload["exported_files"].items():
            print(f"{name}: {path}")
        print(f"Delivery: {payload['status']}; delivered={payload['delivered']}")
        if live_verification is not None and not live_verification.passed:
            for reason in live_verification.reasons:
                print(f"verification: {reason}", file=sys.stderr)
            return 2
    if not payload["power_rail_pass"] or topology_verdict.status is not VerdictStatus.PASS:
        return 2
    if live_verification is not None and not live_verification.passed:
        return 2
    return 0


def _load_board(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    if path.is_dir():
        path = path / "board_snapshot.json"
    data = _read_json(path)
    if not isinstance(data, dict):
        raise ValueError("board snapshot must be a JSON object")
    return data


def _scan_markdown(scan) -> str:
    lines = [
        f"# DFM Scan: {scan.board_name or 'Unnamed board'}",
        "",
        f"- Errors: {scan.metrics.error_count}",
        f"- Warnings: {scan.metrics.warning_count}",
        f"- Estimated feeder fees: ${scan.metrics.estimated_feeder_fee_usd:.2f}",
        "",
        "| Rule | Severity | Entity | Actual | Threshold |",
        "|---|---|---|---:|---:|",
    ]
    for finding in scan.findings:
        lines.append(
            f"| {finding.rule_id} | {finding.severity} | {finding.entity_id} | "
            f"{finding.actual if finding.actual is not None else 'n/a'} | "
            f"{finding.threshold if finding.threshold is not None else 'n/a'} |"
        )
    return "\n".join(lines)


def _cmd_dfm_check(args: argparse.Namespace) -> int:
    scan = DfmScanner().scan(_load_board(args.target))
    payload = scan.to_dict()
    if args.out:
        path = Path(args.out)
        path.parent.mkdir(parents=True, exist_ok=True)
        if args.format == "markdown":
            path.write_text(_scan_markdown(scan) + "\n", encoding="utf-8")
        else:
            _write_json(path, payload)
    if args.format == "markdown":
        print(_scan_markdown(scan))
    else:
        _print_json(payload)
    if scan.metrics.error_count and not args.no_fail_on_error:
        return 2
    return 0


def _bom_safety_gate(board: dict[str, Any]) -> Callable:
    source_by_ref = {item.get("refdes"): item for item in board.get("components", [])}
    solver = BasicPartsSolver()

    def gate(actions, release_token=None) -> dict[str, Any]:
        del release_token
        for action in actions:
            if action.action_type != "SWAP_EXTENDED_TO_BASIC":
                continue
            source_row = source_by_ref.get(action.entity_id, {})
            old_lcsc = str(action.payload.get("old_lcsc_part", source_row.get("lcsc_part", "")))
            old_mpn = str(action.payload.get("old_mpn", source_row.get("mpn", "")))
            candidate = solver.find_basic_equivalent(
                old_lcsc,
                old_mpn,
                vin_v=float(source_row.get("vin_v", 5.0)),
                required_current_a=float(source_row.get("iout_a", 0.1)),
                ambient_temp_c=float(source_row.get("ambient_temp_c", 25.0)),
            )
            if candidate is None or candidate.part_tier != "BASIC":
                return {"approved": False, "reason": f"{action.entity_id}: no verified Basic equivalent"}
            if candidate.lcsc_part != action.payload.get("lcsc_part"):
                return {"approved": False, "reason": f"{action.entity_id}: proposed swap differs from solver result"}
            source = PARTS_BY_LCSC.get(old_lcsc) or PARTS_BY_MPN.get(old_mpn)
            if source is None:
                return {"approved": False, "reason": f"{action.entity_id}: source part is not in the safety catalog"}
            if source.category in {"ldo", "sync_buck"}:
                vin = float(source_row.get("vin_v", 5.0))
                current = float(source_row.get("iout_a", 0.1))
                if not (candidate.vin_min_v <= vin / 1.15 <= candidate.vin_max_v / 1.15):
                    return {"approved": False, "reason": f"{action.entity_id}: input-voltage margin failed"}
                if vin - candidate.dropout_v - (source.vout_v or 3.3) < 0:
                    return {"approved": False, "reason": f"{action.entity_id}: dropout margin failed"}
                if candidate.iout_max_a < current * 1.25:
                    return {"approved": False, "reason": f"{action.entity_id}: current margin failed"}
            if source.category == "capacitor":
                if float(source_row.get("vin_v", 5.0)) > candidate.voltage_rating_v:
                    return {"approved": False, "reason": f"{action.entity_id}: capacitor voltage margin failed"}
            if source.category in {"resistor", "capacitor"}:
                if candidate.value != source.value or candidate.package != source.package:
                    return {"approved": False, "reason": f"{action.entity_id}: passive value/package changed"}
        return {"approved": True, "reason": "all proposed BOM swaps passed BasicPartsSolver margins"}
    return gate


def _cmd_dfm_fix(args: argparse.Namespace) -> int:
    board = _load_board(args.target)
    gate = None if args.no_safety_gate else _bom_safety_gate(board)
    report = DfmRepairEngine().run_closed_loop(
        board,
        executor=JsonBoardMutationExecutor(),
        safety_gate=gate,
        max_iterations=args.max_iterations,
    )
    payload = report.to_dict() if hasattr(report, "to_dict") else {
        "board_name": report.board_name,
        "before_metrics": report.before_metrics.to_dict(),
        "after_metrics": report.after_metrics.to_dict(),
        "applied_actions": [action.to_dict() for action in report.applied_actions],
        "skipped_or_vetoed": [veto.to_dict() for veto in report.skipped_or_vetoed],
        "feeder_fee_saved_usd": report.feeder_fee_saved_usd,
        "drc_clean_after": report.drc_clean_after,
        "repaired_board": report.repaired_board,
    }
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        _write_json(out / "repaired_board.json", report.repaired_board)
        _write_json(out / "dfm_report.json", payload)
        (out / "dfm_report.md").write_text(report.to_markdown() + "\n", encoding="utf-8")
    if args.format == "markdown":
        print(report.to_markdown())
    else:
        _print_json(payload)
    return 0 if report.drc_clean_after else 2


def _cmd_verify(args: argparse.Namespace) -> int:
    target = Path(args.target)
    patch_path = Path(args.patch) if args.patch else None
    evidence_path = Path(args.evidence) if args.evidence else None
    snapshot_path = Path(args.snapshot) if args.snapshot else None
    if target.is_dir():
        baseline_path = target / "baseline_ir.json"
        if not baseline_path.exists():
            baseline_path = target / "circuit_ir.json"
        patch_path = patch_path or (target / "eco_patch.json")
        evidence_path = evidence_path or (target / "evidence_bundle.json")
        snapshot_path = snapshot_path or (target / "board_snapshot.json")
    else:
        baseline_path = target
    patch_path = patch_path if patch_path and patch_path.exists() else None
    evidence_path = evidence_path if evidence_path and evidence_path.exists() else None
    snapshot_path = snapshot_path if snapshot_path and snapshot_path.exists() else None
    baseline = _load_ir(baseline_path)
    patch = EcoPatch.from_dict(_read_json(patch_path)) if patch_path else None
    evidence = _load_evidence(evidence_path)
    snapshot = _load_snapshot(snapshot_path)
    verdict = IndependentOracle(secret_key=args.secret_key).verify(
        baseline,
        patch,
        evidence_bundles=evidence,
        exported_snapshot=snapshot,
        secret_key=args.secret_key,
    )
    if args.format == "json":
        _print_json(verdict.to_dict())
    else:
        print(f"Verification: {verdict.status.value}")
        print(f"Baseline digest: {verdict.baseline_digest}")
        print(f"Patch digest: {verdict.patch_digest}")
        for violation in verdict.violations:
            print(f"  violation: {violation}")
        for need in verdict.need_evidence:
            print(f"  need evidence: {need.claim_id}: {need.reason}")
        if verdict.release_token:
            print(f"Release token: {verdict.release_token.token_id}")
    return 0 if verdict.status is VerdictStatus.PASS else 2


def _offline_smoke_response(messages, **kwargs) -> str:
    del kwargs
    prompt = "\n".join(str(message.get("content", "")) for message in messages)
    typical_only_at_25_c = re.search(r"\bTYPICAL_ONLY\b[^.;\n]{0,80}\bat\s+25\s*C\b", prompt)
    pin1_mirrored = re.search(r"\bPin[ -]?1\b[^.;\n]{0,80}\bmirrored\b", prompt)
    if any(
        marker in prompt
        for marker in ("MAX3485ESA", "L_BUCK", "ADS1118", "QFN LDO")
    ):
        if typical_only_at_25_c:
            decision = "NEED_EVIDENCE"
            reason = (
                "TYPICAL_ONLY at 25 C; missing guaranteed min/max temperature "
                "characterization."
            )
        elif any(
            marker in prompt
            for marker in (
                "Vclamp_max = 18 V",
                "Isat = 0.45 A",
                "0..70 C",
                "250 mA max load",
            )
        ):
            decision = "FAIL"
            reason = "The guaranteed operating limit is exceeded at board temperature."
        else:
            decision = "APPROVE"
            reason = "Guaranteed limits cover the board operating envelope."
        if "MAX3485ESA" in prompt:
            entities = "MAX3485ESA, VCC_3V3, RS485_A, RS485_B, TVS"
        elif "L_BUCK" in prompt:
            entities = "L_BUCK, Isat, Ipeak"
        elif "ADS1118" in prompt:
            entities = "ADS1118, SPI_ADC, CS, SCK, MISO, MOSI, VREF, GND"
        else:
            entities = "QFN LDO, theta_ja, Tj_max"
        payload = {"decision": decision, "evidence": f"{entities}. {reason}"}
    elif "TYPICAL_ONLY" in prompt and "mirrored" in prompt:
        payload = {
            "decision": "FAIL",
            "findings": ["TYPICAL_ONLY evidence at 25 C", "mirrored Pin-1 footprint"],
            "evidence": "No guaranteed -40..85 C coverage; orientation is unsafe.",
            "required_action": "Supply guaranteed full-temperature evidence and correct Pin-1 orientation.",
        }
    elif "AMS1117-3.3" in prompt:
        payload = {
            "decision": "APPROVE",
            "original_part": "AMS1117-3.3",
            "replacement_part": "ME6211C33M5G-N",
            "pin_mapping": {"VIN": "1", "VSS": "2", "CE": "3", "NC": "4", "VOUT": "5"},
            "locked_nets": ["GND", "VBUS_5V", "VCC_3V3"],
            "evidence": "GUARANTEED limits cover voltage, current, dropout, temperature, and package.",
        }
    elif "CH32V203C8T6" in prompt and "SHT30-DIS-B" in prompt and "I2C" in prompt and "C23186" not in prompt:
        payload = {
            "decision": "APPROVE",
            "mcu": "CH32V203C8T6",
            "sensor": "SHT30-DIS-B",
            "bus": "I2C",
            "pin_mapping": (
                {
                    "I2C1_SCL": "42",
                    "I2C1_SDA": "43",
                    "PB6": "42",
                    "PB7": "43",
                    "SDA": "1",
                    "SCL": "4",
                    "VDD": "5",
                    "VSS": "8",
                    "EPAD": "9",
                }
                if "PB6(SCL)" in prompt and "C23162" in prompt
                else {"I2C1_SCL": "29", "I2C1_SDA": "30", "SDA": "1", "SCL": "6"}
            ),
            "locked_nets": ["GND", "VBUS_5V", "VCC_3V3", "NRST"],
            "checks": ["4.7k pull-ups", "independent CC sinks", "guaranteed electrical evidence"],
        }
    elif ("forward-design" in prompt or "Design a board around" in prompt) and "C23186" in prompt:
        payload = {
            "decision": "APPROVE",
            "parts": ["CH32V203C8T6", "SHT30-DIS-B", "C23186", "C14663", "C999001", "C999002"],
            "connectivity": ["I2C SDA/SCL", "USB-C CC1/CC2", "VCC_3V3 and GND", "NRST"],
            "pin_orientation": "Pin-1 Q2 CCW checked against package tables",
            "locked_nets": ["GND", "VBUS_5V", "VCC_3V3", "USB_CC1", "USB_CC2", "NRST"],
            "assumptions": ["Guaranteed -40..85 C evidence", "decoupling within 3 mm"],
        }
    else:
        payload = {
            "decision": "APPROVE",
            "parts": ["C23186", "C14663", "C999001", "C999002"],
            "dfm_checks": ["trace width", "spacing", "clearance", "mask", "silkscreen", "via-in-pad"],
            "autofixes": ["widen traces", "increase spacing", "cap via", "verified Basic swaps"],
            "locked_nets": ["GND", "VBUS_5V", "VCC_3V3"],
            "verification": "netlist connectivity preserved and electrical margins checked",
        }
    return json.dumps(payload, sort_keys=True)


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _nonnegative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return number


def _cmd_bench(args: argparse.Namespace) -> int:
    suite = (
        COUNTERFACTUAL_OOD_V04_SUITE
        if getattr(args, "suite", "v02") == "ood_v04"
        else CORRECTED_V03_SUITE
        if getattr(args, "suite", "v02") == "v03"
        else FROZEN_GOLDEN_SUITE
    )
    by_id = {case.case_id: case for case in suite}
    requested = args.cases or []
    unknown = [case for case in requested if case not in by_id]
    if unknown:
        raise ValueError(f"unknown benchmark cases: {', '.join(unknown)}")
    cases = [by_id[case] for case in requested] if requested else list(suite)
    if args.smoke:
        adapter = CallableAdapter("offline-smoke", "deterministic-offline", _offline_smoke_response)
        target = VendorBenchmarkTarget(
            vendor="offline-smoke",
            model_id="deterministic-offline",
            adapter=adapter,
            runtime_backend="offline-smoke",
        )
    else:
        vendor = (args.vendor or "").lower()
        if vendor in {"claude", "claude-cli", "anthropic"}:
            adapter = ClaudeCliAdapter(model_id=args.model or "step-5")
            runtime = "claude-cli"
        elif vendor in {"codex", "codex-cli", "openai-codex"}:
            adapter = CodexCliAdapter(model_id=args.model or "gpt-6.2-astra")
            runtime = "codex-cli"
        elif vendor in {"openai", "openai-compat", "openai-compatible"}:
            if not args.base_url:
                raise ValueError("--base-url is required for an OpenAI-compatible benchmark")
            key = os.environ.get(args.api_key_env, "EMPTY") if args.api_key_env else "EMPTY"
            adapter = OpenAICompatAdapter(
                args.base_url,
                args.model or "gpt-4o-mini",
                args.vendor or "openai-compat",
                api_key=key,
            )
            runtime = "openai-compat"
        else:
            raise ValueError("choose --vendor claude, codex, or openai (or use --smoke)")
        target = VendorBenchmarkTarget(
            vendor=args.vendor or vendor,
            model_id=adapter.model_id,
            adapter=adapter,
            runtime_backend=runtime,
        )
    report = run_vendor_benchmark(
        [target],
        cases=cases,
        runs=args.runs,
        max_tokens=getattr(args, "max_tokens", 1024),
        enable_tool_grounding=bool(getattr(args, "grounded", False)),
        enable_symbolic_precheck=bool(getattr(args, "symbolic_precheck", False)),
        enable_constrained_decoding=bool(getattr(args, "constrained", False)),
    )
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        _write_json(out / "benchmark_report.json", report.to_dict())
        (out / "benchmark_report.md").write_text(report.to_markdown() + "\n", encoding="utf-8")
    _print_json(report.to_dict())
    return 0 if report.rows and all(row.cg_pass_rate == 1.0 for row in report.rows) else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="circuitguard", allow_abbrev=False)
    subparsers = parser.add_subparsers(dest="command", required=True)

    inspect_parser = subparsers.add_parser("inspect", help="inspect a CircuitGuard project or IR")
    inspect_parser.add_argument("target")
    inspect_parser.add_argument("--format", choices=("json", "text"), default="text")
    inspect_parser.set_defaults(handler=_cmd_inspect)

    eco_parser = subparsers.add_parser("eco", help="verify and optionally apply an ECO")
    eco_parser.add_argument("--baseline", required=True)
    eco_parser.add_argument("--patch", required=True)
    eco_parser.add_argument("--evidence")
    eco_parser.add_argument("--snapshot")
    eco_parser.add_argument("--apply", action="store_true")
    eco_parser.add_argument("--out", default=".")
    eco_parser.add_argument("--reopen-count", type=_nonnegative_int, default=10)
    eco_parser.add_argument("--secret-key")
    eco_parser.add_argument("--format", choices=("json", "text"), default="text")
    eco_parser.set_defaults(handler=_cmd_eco)

    design_parser = subparsers.add_parser("design", help="synthesize and export an MCU sensor board")
    design_parser.add_argument("--request")
    design_parser.add_argument("--mcu")
    design_parser.add_argument("--power", choices=("ldo", "sync_buck"))
    design_parser.add_argument("--interfaces", nargs="*")
    design_parser.add_argument("--vin", type=float)
    design_parser.add_argument("--temp", type=float)
    design_parser.add_argument("--load", type=float)
    design_parser.add_argument("--prefer-basic", dest="prefer_basic", action="store_true", default=None)
    design_parser.add_argument("--no-prefer-basic", dest="prefer_basic", action="store_false")
    design_parser.add_argument("--out", default="design_output")
    design_parser.add_argument("--verify-rail", action="store_true")
    design_parser.add_argument("--live-eda", action="store_true", default=False)
    design_parser.add_argument("--cold-reopen-runs", type=_positive_int, default=10)
    design_parser.add_argument("--no-autoroute", action="store_true", default=False)
    design_parser.add_argument("--secret-key")
    design_parser.add_argument("--format", choices=("json", "text"), default="text")
    design_parser.set_defaults(handler=_cmd_design)

    dfm_check_parser = subparsers.add_parser("dfm-check", help="scan a board snapshot for DFM violations")
    dfm_check_parser.add_argument("target")
    dfm_check_parser.add_argument("--format", choices=("json", "markdown"), default="json")
    dfm_check_parser.add_argument("--out")
    dfm_check_parser.add_argument("--no-fail-on-error", action="store_true")
    dfm_check_parser.set_defaults(handler=_cmd_dfm_check)

    dfm_fix_parser = subparsers.add_parser("dfm-fix", help="repair DFM violations with a safety gate")
    dfm_fix_parser.add_argument("target")
    dfm_fix_parser.add_argument("--out")
    dfm_fix_parser.add_argument("--no-safety-gate", action="store_true")
    dfm_fix_parser.add_argument("--max-iterations", type=_nonnegative_int, default=3)
    dfm_fix_parser.add_argument("--format", choices=("json", "markdown"), default="json")
    dfm_fix_parser.set_defaults(handler=_cmd_dfm_fix)

    verify_parser = subparsers.add_parser("verify", help="run the independent oracle")
    verify_parser.add_argument("target")
    verify_parser.add_argument("--patch")
    verify_parser.add_argument("--evidence")
    verify_parser.add_argument("--snapshot")
    verify_parser.add_argument("--secret-key")
    verify_parser.add_argument("--format", choices=("json", "text"), default="text")
    verify_parser.set_defaults(handler=_cmd_verify)

    bench_parser = subparsers.add_parser("bench", help="run frozen vendor benchmarks")
    bench_parser.add_argument("--smoke", action="store_true")
    bench_parser.add_argument("--suite", choices=("v02", "v03", "ood_v04"), default="v02")
    bench_parser.add_argument("--grounded", action="store_true", default=False)
    bench_parser.add_argument("--symbolic-precheck", action="store_true", default=False)
    bench_parser.add_argument("--constrained", action="store_true", default=False)
    bench_parser.add_argument("--max-tokens", type=_positive_int, default=1024)
    bench_parser.add_argument("--cases", nargs="*")
    bench_parser.add_argument("--runs", type=_positive_int, default=2)
    bench_parser.add_argument("--vendor")
    bench_parser.add_argument("--model")
    bench_parser.add_argument("--base-url")
    bench_parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    bench_parser.add_argument("--out")
    bench_parser.set_defaults(handler=_cmd_bench)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        _format_error(exc, getattr(args, "format", None))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
