"""Isolated, release-authorized application of typed ECO operations."""

from copy import deepcopy
from dataclasses import dataclass, field
import inspect
from pathlib import Path
import shutil
import tempfile
from typing import Any

from ..contracts.netlist import ExportedBoardSnapshot, PhysicalBomRow, PhysicalNetlistRow
from ..contracts.verdict import ReleaseToken
from ..ir.canonical import sha256_digest
from ..ir.circuit_ir import CircuitIR, ComponentIR, ModuleInterfaceContract, NetNode, PinDefinition
from ..ir.eco_patch import (
    AddModuleInterface, EcoPatch, NeedEvidence, PinRemap, ReplacePart, UpdatePassive,
)
from .token_gate import ReleaseTokenError, require_valid_release_token


class LockedNetViolationError(RuntimeError):
    """Raised when an ECO would alter locked-net membership or pin assignments."""


@dataclass
class ExecutionResult:
    success: bool
    level: str
    project_id: str
    baseline_digest: str
    patch_digest: str
    staged_path: str | None = None
    applied_ops: list[str] = field(default_factory=list)
    drc_passed: bool = True
    locked_nets_preserved: bool = True
    snapshot: ExportedBoardSnapshot | None = None
    mutated_ir: CircuitIR | None = None
    reopen_report: dict[str, Any] | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "level": self.level,
            "project_id": self.project_id,
            "baseline_digest": self.baseline_digest,
            "patch_digest": self.patch_digest,
            "staged_path": self.staged_path,
            "applied_ops": list(self.applied_ops),
            "drc_passed": self.drc_passed,
            "locked_nets_preserved": self.locked_nets_preserved,
            "snapshot": self.snapshot.to_dict() if self.snapshot is not None else None,
            "mutated_ir": self.mutated_ir.to_dict() if self.mutated_ir is not None else None,
            "reopen_report": deepcopy(self.reopen_report),
            "error": self.error,
        }


class IsolatedWorkspace:
    """A temporary copy of a caller-owned project; the original is never edited."""

    def __init__(self, project_path: str | Path, workspace_root: str | Path | None = None):
        source = Path(project_path)
        if not source.exists():
            raise FileNotFoundError(f"project path does not exist: {source}")
        parent = Path(workspace_root) if workspace_root is not None else None
        if parent is not None:
            parent.mkdir(parents=True, exist_ok=True)
        self._root = Path(tempfile.mkdtemp(prefix="circuitguard-", dir=parent))
        self.path = self._root / source.name
        try:
            if source.is_dir():
                shutil.copytree(source, self.path)
            else:
                shutil.copy2(source, self.path)
        except Exception:
            shutil.rmtree(self._root, ignore_errors=True)
            raise

    def close(self) -> None:
        shutil.rmtree(self._root, ignore_errors=True)


def _locked_names(ir: CircuitIR) -> set[str]:
    return set(ir.locked_nets) | {name for name, net in ir.nets.items() if net.locked}


def _locked_memberships(ir: CircuitIR) -> dict[str, set[tuple[str, str]]]:
    return {
        name: {(node.refdes, node.pad_number) for node in ir.nets[name].nodes}
        if name in ir.nets else set()
        for name in _locked_names(ir)
    }


def _net_assignments(ir: CircuitIR) -> dict[tuple[str, str], str]:
    return {
        (node.refdes, node.pad_number): name
        for name, net in ir.nets.items()
        for node in net.nodes
    }


def _remap_component(
    ir: CircuitIR,
    component: ComponentIR,
    mapping: dict[str, str],
    assignments: dict[str, str],
) -> None:
    if not mapping or len(set(mapping.values())) != len(mapping):
        raise ValueError(f"{component.refdes}: expected a complete one-to-one pin mapping")
    old_pins = {pin.pin_name: pin for pin in component.pins.values()}
    for name, pad in component.pin_map.items():
        old_pins.setdefault(name, component.pins.get(pad) or PinDefinition(pad, name))
    old_nets = _net_assignments(ir)
    by_pad: dict[str, str] = {}
    for name, net in assignments.items():
        pad = mapping.get(name, name)
        if pad not in mapping.values() or (pad in by_pad and by_pad[pad] != net):
            raise ValueError(f"{component.refdes}: invalid net assignment {name} -> {net}")
        by_pad[pad] = net

    pins: dict[str, PinDefinition] = {}
    additions: list[tuple[str, NetNode]] = []
    for name, pad in mapping.items():
        previous = old_pins.get(name)
        net = by_pad.get(pad)
        if net is None and previous is not None:
            net = old_nets.get((component.refdes, previous.pin_number), previous.net)
        pins[pad] = (
            PinDefinition(pad, name, previous.direction, net, previous.voltage_max_v,
                          previous.required)
            if previous else PinDefinition(pad, name, net=net)
        )
        if net is not None and net in ir.nets:
            additions.append((net, NetNode(component.refdes, pad, name)))
    for net in ir.nets.values():
        net.nodes = [node for node in net.nodes if node.refdes != component.refdes]
    for net_name, node in additions:
        ir.nets[net_name].nodes.append(node)
    component.pin_map = dict(mapping)
    component.pins = pins


def _apply_operation(ir: CircuitIR, operation: Any) -> None:
    if isinstance(operation, AddModuleInterface):
        for component in operation.new_components:
            if component.refdes in ir.components:
                raise ValueError(f"component already exists: {component.refdes}")
            ir.components[component.refdes] = deepcopy(component)
        for net in operation.new_nets:
            if net.name in ir.nets:
                raise ValueError(f"net already exists: {net.name}")
            ir.nets[net.name] = deepcopy(net)
        for name, nodes in operation.net_connections.items():
            if name not in ir.nets:
                raise ValueError(f"unknown net in module connections: {name}")
            current = ir.nets[name].nodes
            for node in nodes:
                if not any((item.refdes, item.pad_number) == (node.refdes, node.pad_number)
                           for item in current):
                    current.append(deepcopy(node))
        ir.power_rails.extend(deepcopy(operation.power_rails))
        ir.modules.append(ModuleInterfaceContract(
            operation.module_id,
            operation.interface_type,
            [item.refdes for item in operation.new_components],
        ))
        return

    if operation.refdes not in ir.components:
        raise ValueError(f"unknown component: {operation.refdes}")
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


def _snapshot_from_ir(ir: CircuitIR, reopen_count: int) -> ExportedBoardSnapshot:
    netlist = [
        PhysicalNetlistRow(refdes, pad, pin.net or "NC")
        for refdes, component in sorted(ir.components.items())
        for pad, pin in sorted(component.pins.items())
    ]
    bom = [
        PhysicalBomRow(
            refdes=refdes,
            mpn=component.mpn,
            lcsc_part=component.lcsc_part,
            package=component.package,
            footprint=component.footprint,
            value=component.value,
            layer=component.layer.value,
            rotation_deg=component.rotation_deg,
            pin_1_quadrant=component.pin_1_quadrant,
            chirality=component.chirality,
        )
        for refdes, component in sorted(ir.components.items())
    ]
    snapshot = ExportedBoardSnapshot(
        project_id=ir.project_id,
        board_digest="0" * 64,
        netlist=netlist,
        bom=bom,
        locked_nets=sorted(_locked_names(ir)),
        copper_locked_nets_hash=ir.metadata.get("copper_locked_nets_hash"),
        reopen_count=reopen_count,
        exporter="circuitguard-executor",
    )
    payload = snapshot.to_dict()
    payload.pop("board_digest")
    snapshot.board_digest = sha256_digest(payload)
    return snapshot


def _resolve(bridge: Any, *names: str) -> Any:
    for name in names:
        current = bridge
        try:
            for part in name.split("."):
                current = current[part] if isinstance(current, dict) else getattr(current, part)
        except (KeyError, AttributeError, TypeError):
            continue
        return current
    return None


def _check_passed(value: Any) -> bool:
    if isinstance(value, dict):
        if value.get("passed") is False or value.get("success") is False:
            return False
        if str(value.get("status", "")).upper() in {"FAIL", "FAILED", "ERROR"}:
            return False
        return True
    return value is True


def _cold_reopen(bridge: Any, staged_path: str, runs: int, ir: CircuitIR) -> dict[str, Any]:
    callback = _resolve(bridge, "cold_reopen_verify", "coldReopenVerify")
    if callback is None:
        raise RuntimeError("live EDA bridge does not provide cold_reopen_verify")
    candidates = {
        "project_path": staged_path, "path": staged_path, "staged_path": staged_path,
        "runs": runs, "reopen_count": runs, "cold_reopen_runs": runs,
        "ir": ir, "mutated_ir": ir,
    }
    try:
        parameters = inspect.signature(callback).parameters
    except (TypeError, ValueError):
        parameters = {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
        kwargs = {"project_path": staged_path, "runs": runs, "mutated_ir": ir}
    else:
        kwargs = {name: value for name, value in candidates.items() if name in parameters}
    result = callback(**kwargs)
    if result is False or (isinstance(result, dict) and
                           (result.get("passed") is False or result.get("success") is False)):
        raise RuntimeError("cold reopen verification failed")
    if not isinstance(result, dict) and result is not True:
        raise RuntimeError("cold reopen verification returned no passing result")
    return result if isinstance(result, dict) else {"passed": True}


class EcoExecutor:
    def __init__(
        self,
        bridge: Any = None,
        *,
        secret_key: str | None = None,
        workspace_root: str | Path | None = None,
    ):
        self.bridge = bridge
        self.secret_key = secret_key
        self.workspace_root = workspace_root

    def classify_patch_level(self, patch: EcoPatch) -> str:
        if not isinstance(patch, EcoPatch):
            raise TypeError("patch must be an EcoPatch")
        for operation in patch.operations:
            if isinstance(operation, (PinRemap, AddModuleInterface, NeedEvidence)):
                return "L2"
            if isinstance(operation, ReplacePart):
                mapping = operation.pin_mapping
                if not mapping or len(set(mapping.values())) != len(mapping):
                    return "L2"
        return "L1"

    def _drive_live_eda(
        self, ir: CircuitIR, patch: EcoPatch, staged_path: str, runs: int,
    ) -> tuple[bool, dict[str, Any]]:
        if self.bridge is None:
            raise RuntimeError("live_eda=True requires an EDA bridge")
        open_project = _resolve(self.bridge, "open_project", "openProject")
        if open_project is not None:
            open_project(staged_path)
        source = _resolve(self.bridge, "sch_SourcePrimitiveComponent")
        if source is None:
            if (hasattr(self.bridge, "session") and hasattr(self.bridge, "invoke")
                    and hasattr(self.bridge, "cold_reopen_verify")):
                with self.bridge.session(staged_path, headless=True) as session_id:
                    prepared = self.bridge.invoke(
                        session_id,
                        """
return (async () => {
  const info = await eda.dmt_Project.getCurrentProjectInfo();
  const ctx = {
    projectId: info.uuid,
    schematicName: info.data[0].schematic.name,
    pageName: info.data[0].schematic.page[0].name,
  };
  const tab = await eda.dmt_EditorControl.openDocument(ctx.schematicName, ctx.pageName);
  await eda.dmt_EditorControl.waitForDocumentReady(tab);
  const sysLib = await eda.lib_LibrariesList.getSystemLibraryUuid();
  return { ctx, sysLib };
})();
""",
                    )
                    context = prepared.get("ctx", {}) if isinstance(prepared, dict) else {}
                    sys_lib = prepared.get("sysLib") if isinstance(prepared, dict) else None
                    for operation in patch.operations:
                        if isinstance(operation, AddModuleInterface):
                            for component in operation.new_components:
                                payload = deepcopy(component).to_dict() if isinstance(
                                    component, ComponentIR
                                ) else deepcopy(component)
                                self.bridge.invoke(
                                    session_id,
                                    """
return (async () => {
  await eda.sch_SourcePrimitiveComponent.add(__CLI__.args);
})();
""",
                                    args=payload,
                                )
                        elif isinstance(operation, (ReplacePart, UpdatePassive)):
                            component = ir.components[operation.refdes]
                            payload = deepcopy(component).to_dict()
                            payload.update(operation.to_dict())
                            self.bridge.invoke(
                                session_id,
                                """
return (async () => {
  const { ctx, sysLib, refdes, payload } = __CLI__.args;
  const primitives = await eda.sch_PrimitiveComponent.getAll();
  const primitive = primitives.find(item => item.designator === refdes);
  if (!primitive) throw new Error(`Component not found: ${refdes}`);
  const lcsc = payload.to_lcsc_part || payload.new_lcsc_part || payload.lcsc_part;
  const mpn = payload.to_mpn || payload.mpn;
  let part = lcsc ? await eda.lib_Device.getByLcscIds(lcsc) : null;
  if (Array.isArray(part)) part = part[0];
  if (!part) {
    const matches = await eda.lib_Device.search(mpn);
    part = Array.isArray(matches) ? matches[0] : matches;
  }
  if (!part) throw new Error(`Library part not found: ${mpn || lcsc}`);
  return await eda.sch_SourcePrimitiveComponent.replace({
    projectId: ctx.projectId,
    schematicName: ctx.schematicName,
    pageName: ctx.pageName,
    primitiveId: primitive.primitiveId,
    libraryUuid: sysLib,
    name: part.name,
  });
})();
""",
                                args={
                                    "ctx": context,
                                    "sysLib": sys_lib,
                                    "refdes": operation.refdes,
                                    "payload": payload,
                                },
                            )
                    self.bridge.invoke(
                        session_id,
                        """
return (async () => {
  await eda.sch_SourceDocument.waitForPersistReady({
    projectId: __CLI__.args.projectId,
    timeoutMs: 60000,
  });
})();
""",
                        args={"projectId": context.get("projectId")},
                    )
                    self.bridge.invoke(
                        session_id,
                        "return (async () => { await eda.sch_Document.save(); })();",
                    )
                    self.bridge.invoke(
                        session_id,
                        """
return (async () => {
  await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 });
})();
""",
                    )
                    sch_check = self.bridge.invoke(
                        session_id,
                        """
return (async () => {
  const result = await eda.sch_Drc.check(true, false, true);
  if (Array.isArray(result) && result.some(item => item.type === 'error')) {
    throw new Error('schematic DRC failed');
  }
  return result;
})();
""",
                    )
                    if isinstance(sch_check, list):
                        if any(isinstance(item, dict) and item.get("type") == "error"
                               for item in sch_check):
                            raise RuntimeError("schematic DRC failed")
                    elif not _check_passed(sch_check):
                        raise RuntimeError("schematic DRC failed")
                    # force=true suppresses the import-changes confirmation dialog.
                    pcb_check = self.bridge.invoke(
                        session_id,
                        """
return (async () => {
  const info = await eda.dmt_Project.getCurrentProjectInfo();
  const pcbUuid = info.data[0].pcb?.uuid;
  if (!pcbUuid) return null;
  const tab = await eda.dmt_EditorControl.openDocument(pcbUuid);
  await eda.dmt_EditorControl.waitForDocumentReady(tab);
  await eda.pcb_Document.importChanges(undefined, true);
  await eda.pcb_Document.save();
  const result = await eda.pcb_Drc.check(true, false, false);
  if (Array.isArray(result) && result.some(item => item.type === 'error')) {
    throw new Error('PCB DRC failed');
  }
  return result;
})();
""",
                    )
                    if pcb_check is not None:
                        if isinstance(pcb_check, list):
                            if any(isinstance(item, dict) and item.get("type") == "error"
                                   for item in pcb_check):
                                raise RuntimeError("PCB DRC failed")
                        elif not _check_passed(pcb_check):
                            raise RuntimeError("PCB DRC failed")
                report = _cold_reopen(self.bridge, staged_path, runs, ir)
                return True, report
            raise RuntimeError("EDA bridge does not provide sch_SourcePrimitiveComponent")
        for operation in patch.operations:
            if isinstance(operation, AddModuleInterface):
                add = _resolve(source, "add")
                if add is None:
                    raise RuntimeError("EDA bridge does not provide component add")
                for component in operation.new_components:
                    add(deepcopy(component).to_dict() if isinstance(component, ComponentIR)
                        else deepcopy(component))
            elif isinstance(operation, (ReplacePart, UpdatePassive)):
                replace = _resolve(source, "replace")
                if replace is None:
                    raise RuntimeError("EDA bridge does not provide component replace")
                component = ir.components[operation.refdes]
                payload = deepcopy(component).to_dict()
                payload.update(operation.to_dict())
                replace(operation.refdes, payload)
        ready = _resolve(self.bridge, "waitForPersistReady", "wait_for_persist_ready")
        if ready is None:
            raise RuntimeError("EDA bridge does not provide waitForPersistReady")
        ready()
        sch_check = _resolve(self.bridge, "sch_Drc.check", "sch_drc.check")
        if sch_check is None or not _check_passed(sch_check()):
            raise RuntimeError("schematic DRC failed")
        import_changes = _resolve(self.bridge, "pcb_Document.importChanges")
        if import_changes is None:
            raise RuntimeError("EDA bridge does not provide pcb_Document.importChanges")
        import_changes(None, True)
        pcb_check = _resolve(self.bridge, "pcb_Drc.check", "pcb_drc.check")
        if pcb_check is None or not _check_passed(pcb_check()):
            raise RuntimeError("PCB DRC failed")
        report = _cold_reopen(self.bridge, staged_path, runs, ir)
        return True, report

    def execute_patch(
        self,
        baseline_ir: CircuitIR,
        patch: EcoPatch,
        release_token: ReleaseToken | dict[str, Any] | None,
        *,
        project_path: str | Path | None = None,
        live_eda: bool = False,
        cold_reopen_runs: int = 1,
        output_dir: str | Path | None = None,
    ) -> ExecutionResult:
        # Authorization must precede validation that could touch a workspace or EDA.
        require_valid_release_token(
            release_token,
            baseline_digest=baseline_ir.compute_digest(),
            patch=patch,
            secret_key=self.secret_key,
        )
        if not isinstance(patch, EcoPatch):
            raise TypeError("patch must be an EcoPatch")
        if any(isinstance(operation, NeedEvidence) for operation in patch.operations):
            raise ReleaseTokenError("patch still contains unresolved NeedEvidence operations")
        if patch.project_id != baseline_ir.project_id:
            raise ValueError("patch project_id does not match baseline")
        if patch.baseline_digest != baseline_ir.compute_digest():
            raise ValueError("patch baseline_digest does not match baseline")
        if type(cold_reopen_runs) is not int or cold_reopen_runs < 1:
            raise ValueError("cold_reopen_runs must be a positive integer")

        baseline_digest = baseline_ir.compute_digest()
        patch_digest = patch.compute_digest()
        level = self.classify_patch_level(patch)
        workspace: IsolatedWorkspace | None = None
        try:
            if project_path is not None:
                workspace = IsolatedWorkspace(
                    project_path,
                    self.workspace_root if self.workspace_root is not None else output_dir,
                )
            mutated_ir = deepcopy(baseline_ir)
            locked_before = _locked_memberships(baseline_ir)
            for operation in patch.operations:
                if isinstance(operation, NeedEvidence):
                    raise ReleaseTokenError(
                        "patch still contains unresolved NeedEvidence operations"
                    )
                _apply_operation(mutated_ir, operation)
            locked_after = _locked_memberships(mutated_ir)
            if locked_before != locked_after or set(baseline_ir.locked_nets) != set(mutated_ir.locked_nets):
                changed = sorted(name for name in locked_before.keys() | locked_after.keys()
                                 if locked_before.get(name) != locked_after.get(name))
                raise LockedNetViolationError(
                    "locked-net invariance violated: " + ", ".join(changed)
                )
            for name in _locked_names(baseline_ir):
                if name not in mutated_ir.nets:
                    raise LockedNetViolationError(f"locked net removed: {name}")
                if baseline_ir.nets[name].locked and not mutated_ir.nets[name].locked:
                    raise LockedNetViolationError(f"locked net lost its lock: {name}")

            snapshot = _snapshot_from_ir(mutated_ir, cold_reopen_runs)
            reopen_report = None
            if live_eda:
                if workspace is None:
                    raise ValueError("live_eda=True requires project_path")
                _, reopen_report = self._drive_live_eda(
                    mutated_ir, patch, str(workspace.path), cold_reopen_runs,
                )
                if isinstance(reopen_report.get("snapshot"), ExportedBoardSnapshot):
                    snapshot = reopen_report["snapshot"]
                elif isinstance(reopen_report.get("snapshot"), dict):
                    snapshot = ExportedBoardSnapshot.from_dict(reopen_report["snapshot"])
                elif type(reopen_report.get("reopen_count")) is int:
                    snapshot.reopen_count = reopen_report["reopen_count"]

            return ExecutionResult(
                success=True,
                level=level,
                project_id=baseline_ir.project_id,
                baseline_digest=baseline_digest,
                patch_digest=patch_digest,
                staged_path=str(workspace.path) if workspace is not None else None,
                applied_ops=[operation.op_type for operation in patch.operations],
                snapshot=snapshot,
                mutated_ir=mutated_ir,
                reopen_report=reopen_report,
            )
        except Exception:
            if workspace is not None:
                workspace.close()
            raise

    def execute_patch_safe(
        self,
        baseline_ir: CircuitIR,
        patch: EcoPatch,
        release_token: ReleaseToken | dict[str, Any] | None,
        *,
        project_path: str | Path | None = None,
        live_eda: bool = False,
        cold_reopen_runs: int = 1,
        output_dir: str | Path | None = None,
    ) -> ExecutionResult:
        try:
            return self.execute_patch(
                baseline_ir,
                patch,
                release_token,
                project_path=project_path,
                live_eda=live_eda,
                cold_reopen_runs=cold_reopen_runs,
                output_dir=output_dir,
            )
        except (ReleaseTokenError, LockedNetViolationError, ValueError, RuntimeError) as exc:
            patch_digest = patch.compute_digest() if isinstance(patch, EcoPatch) else ""
            return ExecutionResult(
                success=False,
                level=self.classify_patch_level(patch) if isinstance(patch, EcoPatch) else "UNKNOWN",
                project_id=baseline_ir.project_id,
                baseline_digest=baseline_ir.compute_digest(),
                patch_digest=patch_digest,
                locked_nets_preserved=not isinstance(exc, LockedNetViolationError),
                error=str(exc),
            )
