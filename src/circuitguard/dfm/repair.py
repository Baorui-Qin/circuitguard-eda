"""Safe DFM repair planning, transactional execution, and closed-loop reports."""

from __future__ import annotations

import inspect
from copy import deepcopy
from dataclasses import dataclass, field
from math import cos, hypot, pi, sin
from typing import Any, Callable, Mapping, Protocol, Union, cast, runtime_checkable

from ..design_modules.catalog import PARTS_CATALOG
from ..design_modules.solver import BasicPartsSolver
from .rules import (
    DFM_BOM_EXTENDED_PART,
    DFM_COMPONENT_CLEARANCE,
    DFM_SILKSCREEN_TO_PAD,
    DFM_SOLDER_MASK_DAM,
    DFM_TRACE_SPACING,
    DFM_TRACE_WIDTH,
    DFM_VIA_IN_PAD_POFV,
    FEEDER_SETUP_FEE_USD,
    DfmFinding,
    DfmMetrics,
)
from .scanner import (
    DfmScanResult,
    DfmScanner,
    component_clearance_mm,
    to_float,
    track_clearance_mm,
    track_via_clearance_mm,
)

SafetyGateResult = bool | Mapping[str, Any]
SafetyGate = Callable[[list["DfmRepairAction"], str | None], SafetyGateResult]
ExecutorCallback = Callable[..., Union[dict[str, Any], "RepairExecutionResult", None]]


@dataclass
class SafetyVeto:
    """A repair that was intentionally not applied."""

    action_type: str
    entity_type: str
    entity_id: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_type": self.action_type,
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "reason": self.reason,
        }


@dataclass
class DfmRepairAction:
    """A deterministic, serializable board mutation."""

    action_type: str
    entity_type: str
    entity_id: str
    description: str
    payload: dict[str, Any] = field(default_factory=dict)
    net: str | None = None
    entity_index: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_type": self.action_type,
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "description": self.description,
            "payload": dict(self.payload),
            "net": self.net,
            "entity_index": self.entity_index,
        }


@dataclass
class RepairExecutionResult:
    """Outcome of applying a batch of repairs."""

    success: bool
    board: dict[str, Any] | None = None
    applied_actions: list[DfmRepairAction] = field(default_factory=list)
    skipped_or_vetoed: list[SafetyVeto] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "board": self.board,
            "applied_actions": [action.to_dict() for action in self.applied_actions],
            "skipped_or_vetoed": [veto.to_dict() for veto in self.skipped_or_vetoed],
            "error": self.error,
        }


def compute_dfm_quality_metrics(
    before_metrics: DfmMetrics, after_metrics: DfmMetrics,
) -> dict[str, Any]:
    """Summarize DFM improvement and the worst remaining clearance margin."""

    margins = []
    if after_metrics.min_trace_spacing_mil is not None:
        margins.append((after_metrics.min_trace_spacing_mil - 5.0) * 0.0254)
    if after_metrics.min_component_clearance_mm is not None:
        margins.append(after_metrics.min_component_clearance_mm - 0.15)
    if after_metrics.min_solder_mask_dam_mm is not None:
        margins.append(after_metrics.min_solder_mask_dam_mm - 0.10)
    if after_metrics.min_silkscreen_to_pad_mm is not None:
        margins.append(after_metrics.min_silkscreen_to_pad_mm - 0.15)
    reduction = (
        round((before_metrics.error_count - after_metrics.error_count)
              / before_metrics.error_count * 100.0, 2)
        if before_metrics.error_count > 0 else 0.0
    )
    return {
        "dfm_score_before": before_metrics.dfm_score_0_100,
        "dfm_score_after": after_metrics.dfm_score_0_100,
        "violation_reduction_pct": reduction,
        "smt_fee_reduction_usd": round(
            before_metrics.estimated_feeder_fee_usd - after_metrics.estimated_feeder_fee_usd, 2,
        ),
        "worst_clearance_margin_mm": round(min(margins), 4) if margins else None,
    }


@dataclass
class DfmReport:
    """Quantitative before/after result of a closed-loop DFM repair run."""

    board_name: str
    before_metrics: DfmMetrics
    after_metrics: DfmMetrics
    applied_actions: list[DfmRepairAction]
    skipped_or_vetoed: list[SafetyVeto]
    feeder_fee_saved_usd: float
    drc_clean_after: bool
    repaired_board: dict[str, Any]
    notes: list[str] = field(default_factory=list)
    dfm_quality_metrics: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.dfm_quality_metrics:
            self.dfm_quality_metrics = compute_dfm_quality_metrics(
                self.before_metrics, self.after_metrics,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "board_name": self.board_name,
            "before_metrics": self.before_metrics.to_dict(),
            "after_metrics": self.after_metrics.to_dict(),
            "applied_actions": [action.to_dict() for action in self.applied_actions],
            "skipped_or_vetoed": [veto.to_dict() for veto in self.skipped_or_vetoed],
            "feeder_fee_saved_usd": self.feeder_fee_saved_usd,
            "drc_clean_after": self.drc_clean_after,
            "repaired_board": self.repaired_board,
            "notes": list(self.notes),
            "dfm_quality_metrics": dict(self.dfm_quality_metrics),
        }

    def to_markdown(self) -> str:
        before = self.before_metrics
        after = self.after_metrics
        rows = [
            ("Total findings", before.total_findings, after.total_findings),
            ("Errors", before.error_count, after.error_count),
            ("Warnings", before.warning_count, after.warning_count),
            ("Extended part placements", before.extended_parts_count, after.extended_parts_count),
            ("Unique Extended parts", before.unique_extended_parts_count, after.unique_extended_parts_count),
            ("Estimated feeder fees (USD)", f"${before.estimated_feeder_fee_usd:.2f}", f"${after.estimated_feeder_fee_usd:.2f}"),
            ("Minimum trace width (mil)", _format_metric(before.min_trace_width_mil), _format_metric(after.min_trace_width_mil)),
            ("Minimum trace spacing (mil)", _format_metric(before.min_trace_spacing_mil), _format_metric(after.min_trace_spacing_mil)),
            ("Minimum component clearance (mm)", _format_metric(before.min_component_clearance_mm), _format_metric(after.min_component_clearance_mm)),
            ("Minimum solder mask dam (mm)", _format_metric(before.min_solder_mask_dam_mm), _format_metric(after.min_solder_mask_dam_mm)),
            ("Minimum silkscreen clearance (mm)", _format_metric(before.min_silkscreen_to_pad_mm), _format_metric(after.min_silkscreen_to_pad_mm)),
            ("Uncapped via-in-pad count", before.uncapped_via_in_pad_count, after.uncapped_via_in_pad_count),
            ("DFM score (0-100)", before.dfm_score_0_100, after.dfm_score_0_100),
        ]
        lines = [
            f"# DFM Report: {self.board_name or 'Unnamed board'}",
            "",
            "| Metric | Before | After |",
            "|---|---:|---:|",
        ]
        lines.extend(f"| {name} | {before_value} | {after_value} |" for name, before_value, after_value in rows)
        lines.extend(
            [
                "",
                f"- Applied repairs: **{len(self.applied_actions)}**",
                f"- Skipped/vetoed: **{len(self.skipped_or_vetoed)}**",
                f"- Feeder fee saved: **${self.feeder_fee_saved_usd:.2f}**",
                f"- DRC clean after repair: **{'Yes' if self.drc_clean_after else 'No'}**",
            ]
        )
        if self.applied_actions:
            lines.extend(["", "## Applied actions"])
            lines.extend(
                f"- `{action.action_type}` on {action.entity_type} `{action.entity_id}`: {action.description}"
                for action in self.applied_actions
            )
        if self.skipped_or_vetoed:
            lines.extend(["", "## Skipped or vetoed"])
            lines.extend(
                f"- `{veto.action_type}` on {veto.entity_type} `{veto.entity_id}`: {veto.reason}"
                for veto in self.skipped_or_vetoed
            )
        return "\n".join(lines)


@runtime_checkable
class BoardMutationExecutor(Protocol):
    """Executor interface used by :class:`DfmRepairEngine`."""

    def apply(
        self,
        board: dict[str, Any],
        actions: list[DfmRepairAction],
        *,
        release_token: str | None = None,
    ) -> RepairExecutionResult:
        ...


def _format_metric(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.4g}"


def _netlist_signature(board: Mapping[str, Any]) -> tuple[tuple[str, str, str], ...]:
    edges: list[tuple[str, str, str]] = []
    for edge in board.get("netlist_edges", []):
        if isinstance(edge, Mapping):
            refdes = edge.get("refdes", edge.get("component", edge.get("ref")))
            pad = edge.get("pad_number", edge.get("pad", edge.get("pin")))
            net = edge.get("net")
        elif isinstance(edge, (list, tuple)) and len(edge) >= 3:
            refdes, pad, net = edge[:3]
        else:
            raise ValueError("netlist_edges entries must be [refdes, pad, net] or equivalent dicts")
        if refdes is None or pad is None or net is None:
            raise ValueError("netlist edge is missing refdes, pad, or net")
        edges.append((str(refdes), str(pad), str(net)))
    return tuple(sorted(edges))


def _invoke_with_release_token(
    callback: Callable[..., Any],
    *args: Any,
    release_token: str | None,
) -> Any:
    """Call integrations with a release token only when their signature accepts it."""
    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError):
        return callback(*args, release_token=release_token)
    parameters = signature.parameters
    accepts_kwargs = any(
        parameter.kind == inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )
    if accepts_kwargs or "release_token" in parameters:
        return callback(*args, release_token=release_token)
    positional = [
        parameter for parameter in parameters.values()
        if parameter.kind in {
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        }
    ]
    if len(positional) >= len(args) + 1:
        return callback(*args, release_token)
    return callback(*args)


def _gate_decision(
    safety_gate: Any,
    actions: list[DfmRepairAction],
    release_token: str | None,
) -> tuple[bool, str | None, str]:
    gate = safety_gate
    if not callable(gate):
        gate = getattr(safety_gate, "verify", None)
    if not callable(gate):
        return False, None, "safety_gate is not callable and has no verify() method"
    result = _invoke_with_release_token(gate, actions, release_token=release_token)
    if isinstance(result, bool):
        return result, release_token, "" if result else "safety gate rejected the repairs"
    if isinstance(result, Mapping):
        approved = any(
            bool(result.get(key))
            for key in ("approved", "passed", "ok", "safe", "verified")
        )
        token = result.get("release_token", release_token)
        message = str(result.get("reason") or result.get("message") or "")
        return approved, str(token) if token is not None else None, message
    approved = bool(getattr(result, "approved", False))
    token = getattr(result, "release_token", release_token)
    message = str(getattr(result, "reason", "") or "")
    return approved, str(token) if token is not None else None, message


class JsonBoardMutationExecutor:
    """Apply JSON mutations transactionally on a deep copy."""

    def apply(
        self,
        board: dict[str, Any],
        actions: list[DfmRepairAction],
        *,
        release_token: str | None = None,
    ) -> RepairExecutionResult:
        del release_token
        working = deepcopy(board)
        try:
            original_signature = _netlist_signature(board)
            for action in actions:
                _apply_action(working, action)
            if _netlist_signature(working) != original_signature:
                raise ValueError("netlist connectivity changed during repair")
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            return RepairExecutionResult(
                success=False,
                applied_actions=[],
                error=str(exc),
            )
        return RepairExecutionResult(
            success=True,
            board=working,
            applied_actions=list(actions),
        )


class CallbackBoardMutationExecutor:
    """Wrap an external EDA callback and optional oracle safety gate."""

    def __init__(
        self,
        callback: ExecutorCallback,
        *,
        safety_gate: Any = None,
        release_token: str | None = None,
    ) -> None:
        self.callback = callback
        self.safety_gate = safety_gate
        self.release_token = release_token

    def apply(
        self,
        board: dict[str, Any],
        actions: list[DfmRepairAction],
        *,
        release_token: str | None = None,
    ) -> RepairExecutionResult:
        token = release_token or self.release_token
        if self.safety_gate is not None:
            approved, token, reason = _gate_decision(self.safety_gate, actions, token)
            if not approved:
                return RepairExecutionResult(
                    success=False,
                    skipped_or_vetoed=[
                        SafetyVeto(action.action_type, action.entity_type, action.entity_id, reason)
                        for action in actions
                    ],
                    error=reason or "safety gate rejected the repairs",
                )
        working = deepcopy(board)
        try:
            result = _invoke_with_release_token(
                self.callback, working, actions, release_token=token,
            )
            if result is None:
                repaired = working
                applied = list(actions)
                skipped: list[SafetyVeto] = []
            elif isinstance(result, RepairExecutionResult):
                repaired = result.board
                applied = result.applied_actions
                skipped = result.skipped_or_vetoed
            elif isinstance(result, Mapping):
                repaired = dict(result)
                applied = list(actions)
                skipped = []
            else:
                return RepairExecutionResult(
                    success=False,
                    error="external executor must return a board mapping, RepairExecutionResult, or None",
                )
            if repaired is None:
                return RepairExecutionResult(success=False, error="external executor returned no board")
            if _netlist_signature(repaired) != _netlist_signature(board):
                raise ValueError("external executor changed netlist connectivity")
        except Exception as exc:
            return RepairExecutionResult(
                success=False,
                error=str(exc),
            )
        return RepairExecutionResult(
            success=True,
            board=repaired,
            applied_actions=applied,
            skipped_or_vetoed=skipped,
        )


ExternalBoardMutationExecutor = CallbackBoardMutationExecutor


def _entity(
    board: Mapping[str, Any], collection: str, action: DfmRepairAction,
) -> dict[str, Any]:
    items = board.get(collection, [])
    index = action.entity_index
    if index is not None and 0 <= index < len(items):
        candidate = items[index]
        candidate_id = candidate.get("id") or candidate.get("refdes")
        if candidate_id is None or str(candidate_id) == action.entity_id:
            return candidate
    for item in items:
        item_id = item.get("id") or item.get("refdes")
        if item_id is not None and str(item_id) == action.entity_id:
            return item
    raise KeyError(f"{collection} entity {action.entity_id!r} not found")


def _apply_action(board: dict[str, Any], action: DfmRepairAction) -> None:
    collection = {
        "track": "tracks",
        "component": "components",
        "via": "vias",
    }[action.entity_type]
    item = _entity(board, collection, action)
    payload = action.payload
    if action.action_type == "WIDEN_TRACE":
        item["width_mil"] = payload["new_width_mil"]
    elif action.action_type == "INCREASE_TRACE_SPACING":
        for key in ("x1_mm", "y1_mm", "x2_mm", "y2_mm"):
            if key in payload:
                item[key] = payload[key]
        item["clearance_to_nearest_mil"] = payload["new_clearance_mil"]
    elif action.action_type == "MOVE_COMPONENT_CLEARANCE":
        if payload.get("new_x_mm") is not None:
            item["x_mm"] = payload["new_x_mm"]
        if payload.get("new_y_mm") is not None:
            item["y_mm"] = payload["new_y_mm"]
        item["clearance_to_nearest_mm"] = payload["new_clearance_mm"]
    elif action.action_type == "ADJUST_SOLDER_MASK_DAM":
        item["solder_mask_expansion_mm"] = payload["new_expansion_mm"]
        item["min_pad_mask_dam_mm"] = payload["new_mask_dam_mm"]
    elif action.action_type == "OFFSET_SILKSCREEN":
        item["silkscreen_to_pad_mm"] = payload["new_clearance_mm"]
    elif action.action_type == "CAP_OR_RELOCATE_VIA_IN_PAD":
        if payload["mode"] == "CAP":
            item["capped"] = True
            item["via_mode"] = "POFV_CAPPED"
        elif payload["mode"] == "RELOCATE":
            item["x_mm"] = payload["new_x_mm"]
            item["y_mm"] = payload["new_y_mm"]
            item["in_pad"] = False
            item["pad_refdes"] = []
            board.setdefault("tracks", []).append(deepcopy(payload["dog_bone_track"]))
        else:
            raise ValueError(f"unknown via repair mode {payload['mode']!r}")
    elif action.action_type == "SWAP_EXTENDED_TO_BASIC":
        for key in ("mpn", "lcsc_part", "part_tier", "package", "unit_price_usd"):
            if key in payload:
                item[key] = payload[key]
        if "feeder_fee_usd" in item or "feeder_fee_usd" in payload:
            item["feeder_fee_usd"] = 0.0
    else:
        raise ValueError(f"unknown repair action {action.action_type!r}")


def _is_power_net(net: str | None) -> bool:
    if not net:
        return False
    upper = net.strip().upper()
    if upper in {"GND", "GROUND", "VCC", "VDD", "VIN", "VBUS", "VOUT", "3V3", "5V", "5V0", "12V"}:
        return True
    return any(token in upper for token in ("PWR", "POWER", "VBUS", "VCC", "VDD")) or upper.endswith("V")


def _track_geometry_clearance_mil(board: Mapping[str, Any], index: int) -> float | None:
    tracks = board.get("tracks", [])
    track = tracks[index]
    values: list[float] = []
    for other_index, other in enumerate(tracks):
        if other_index == index or track.get("net") == other.get("net"):
            continue
        clearance = track_clearance_mm(track, other)
        if clearance is not None:
            values.append(clearance / 0.0254)
    for via in board.get("vias", []):
        if track.get("net") == via.get("net"):
            continue
        clearance = track_via_clearance_mm(track, via)
        if clearance is not None:
            values.append(clearance / 0.0254)
    return min(values) if values else None


def _component_geometry_clearance_mm(board: Mapping[str, Any], index: int) -> float | None:
    components = board.get("components", [])
    component = components[index]
    values: list[float] = []
    for other_index, other in enumerate(components):
        if other_index == index or component.get("refdes") == other.get("refdes"):
            continue
        clearance = component_clearance_mm(component, other)
        if clearance is not None:
            values.append(clearance)
    return min(values) if values else None


def _inside_board(
    board: Mapping[str, Any], x1: float, y1: float, x2: float, y2: float,
) -> bool:
    width = to_float(board.get("width_mm"))
    height = to_float(board.get("height_mm"))
    if width is None or height is None or width <= 0 or height <= 0:
        return True
    return (
        0 <= min(x1, x2) <= max(x1, x2) <= width
        and 0 <= min(y1, y2) <= max(y1, y2) <= height
    )


def _component_inside_board(board: Mapping[str, Any], component: Mapping[str, Any]) -> bool:
    width = to_float(board.get("width_mm"))
    height = to_float(board.get("height_mm"))
    x = to_float(component.get("x_mm"))
    y = to_float(component.get("y_mm"))
    body_width = to_float(component.get("width_mm"))
    body_height = to_float(component.get("height_mm"))
    if None in (width, height, x, y, body_width, body_height) or width <= 0 or height <= 0:
        return True
    return (
        x - body_width / 2 >= 0 and x + body_width / 2 <= width
        and y - body_height / 2 >= 0 and y + body_height / 2 <= height
    )


def _offsets() -> list[tuple[float, float]]:
    return [(cos(angle * pi / 4), sin(angle * pi / 4)) for angle in range(8)]


def _swap_safety(
    source: Any,
    candidate: Any,
    *,
    vin_v: float,
    required_current_a: float,
    ambient_temp_c: float,
) -> tuple[bool, dict[str, float], str]:
    if candidate is None or candidate.part_tier != "BASIC":
        return False, {}, "no Basic equivalent was found"
    if not (candidate.temp_min_c <= ambient_temp_c <= candidate.temp_max_c):
        return False, {}, "Basic equivalent does not cover the ambient temperature"
    checks = {
        "temperature_margin_c": min(
            ambient_temp_c - candidate.temp_min_c,
            candidate.temp_max_c - ambient_temp_c,
        )
    }
    if source is not None and source.category in {"ldo", "sync_buck"}:
        effective_vin = vin_v / 1.15
        if not (candidate.vin_min_v <= effective_vin <= candidate.vin_max_v / 1.15):
            return False, checks, "Basic equivalent fails the 15% input-voltage margin"
        dropout_margin = vin_v - candidate.dropout_v - (source.vout_v or 3.3)
        current_headroom = candidate.iout_max_a - required_current_a * 1.25
        checks.update(
            {
                "dropout_margin_v": dropout_margin,
                "current_headroom_a": current_headroom,
            }
        )
        if dropout_margin < 0 or current_headroom < 0:
            return False, checks, "Basic equivalent fails dropout or current headroom"
    if source is not None and source.category == "capacitor":
        if vin_v > candidate.voltage_rating_v:
            return False, checks, "Basic capacitor voltage rating is below the connected rail"
        checks["voltage_headroom_v"] = candidate.voltage_rating_v - vin_v
    if source is not None and source.category in {"resistor", "capacitor"}:
        if candidate.package != source.package or candidate.value != source.value:
            return False, checks, "Basic passive is not the same value/package"
    return True, checks, ""


class DfmRepairEngine:
    """Plan and apply deterministic repairs while preserving connectivity."""

    def __init__(self, parts_solver: BasicPartsSolver | None = None) -> None:
        self.parts_solver = parts_solver or BasicPartsSolver()
        self.scanner = DfmScanner(self.parts_solver)
        self._last_vetoes: list[SafetyVeto] = []

    def plan_repairs(
        self, scan_result: DfmScanResult, board: dict[str, Any],
    ) -> list[DfmRepairAction]:
        actions: list[DfmRepairAction] = []
        vetoes: list[SafetyVeto] = []
        handled_bom: set[str] = set()
        locked_nets = {str(net) for net in board.get("locked_nets", [])}
        locked_refdes = {str(ref) for ref in board.get("locked_refdes", [])}

        for finding in scan_result.findings:
            index = finding.metadata.get("index")
            index = index if isinstance(index, int) else None
            net = finding.net
            if finding.rule_id == DFM_TRACE_WIDTH.rule_id:
                if net in locked_nets:
                    vetoes.append(SafetyVeto("WIDEN_TRACE", "track", finding.entity_id, "net is locked"))
                    continue
                track = self._finding_entity(board, "tracks", finding, index)
                width = to_float(track.get("width_mil"))
                if width is None:
                    vetoes.append(SafetyVeto("WIDEN_TRACE", "track", finding.entity_id, "trace width is missing"))
                    continue
                target = 6.0 if _is_power_net(net) else max(5.0, width)
                actions.append(
                    DfmRepairAction(
                        "WIDEN_TRACE",
                        "track",
                        finding.entity_id,
                        f"Widen trace from {width:g} to {target:g} mil.",
                        {"old_width_mil": width, "new_width_mil": target},
                        net,
                        index,
                    )
                )
            elif finding.rule_id == DFM_TRACE_SPACING.rule_id:
                action, veto = self._plan_trace_spacing(board, finding, index, locked_nets)
                if action is not None:
                    actions.append(action)
                elif veto is not None:
                    vetoes.append(veto)
            elif finding.rule_id == DFM_COMPONENT_CLEARANCE.rule_id:
                action, veto = self._plan_component_move(board, finding, index, locked_refdes)
                if action is not None:
                    actions.append(action)
                elif veto is not None:
                    vetoes.append(veto)
            elif finding.rule_id == DFM_SOLDER_MASK_DAM.rule_id:
                action, veto = self._plan_mask_dam(board, finding, index, locked_refdes)
                if action is not None:
                    actions.append(action)
                elif veto is not None:
                    vetoes.append(veto)
            elif finding.rule_id == DFM_SILKSCREEN_TO_PAD.rule_id:
                if finding.entity_id in locked_refdes:
                    vetoes.append(SafetyVeto("OFFSET_SILKSCREEN", "component", finding.entity_id, "component is locked"))
                    continue
                component = self._finding_entity(board, "components", finding, index)
                current = to_float(component.get("silkscreen_to_pad_mm"))
                if current is None:
                    vetoes.append(SafetyVeto("OFFSET_SILKSCREEN", "component", finding.entity_id, "silkscreen clearance is missing"))
                    continue
                actions.append(
                    DfmRepairAction(
                        "OFFSET_SILKSCREEN",
                        "component",
                        finding.entity_id,
                        "Offset silkscreen label to 0.20 mm pad clearance.",
                        {"old_clearance_mm": current, "new_clearance_mm": 0.20},
                        entity_index=index,
                    )
                )
            elif finding.rule_id == DFM_VIA_IN_PAD_POFV.rule_id:
                if net in locked_nets:
                    vetoes.append(SafetyVeto("CAP_OR_RELOCATE_VIA_IN_PAD", "via", finding.entity_id, "net is locked"))
                    continue
                via = self._finding_entity(board, "vias", finding, index)
                mode = str(via.get("via_mode", "")).upper()
                if "THERMAL" in mode:
                    vetoes.append(SafetyVeto("CAP_OR_RELOCATE_VIA_IN_PAD", "via", finding.entity_id, "thermal vias require manual review"))
                    continue
                if any(token in mode for token in ("UNCAPPED_ONLY", "NO_CAP", "CAPPING_UNSUPPORTED")):
                    action, veto = self._plan_via_relocation(board, via, finding, index)
                    if action is not None:
                        actions.append(action)
                    elif veto is not None:
                        vetoes.append(veto)
                    continue
                actions.append(
                    DfmRepairAction(
                        "CAP_OR_RELOCATE_VIA_IN_PAD",
                        "via",
                        finding.entity_id,
                        "Cap via-in-pad and mark it POFV_CAPPED.",
                        {"mode": "CAP", "capped": True, "via_mode": "POFV_CAPPED"},
                        net,
                        index,
                    )
                )
            elif finding.rule_id == DFM_BOM_EXTENDED_PART.rule_id:
                handled_bom.add(finding.entity_id)
                action, veto = self._plan_bom_swap(board, finding.entity_id, index, locked_refdes)
                if action is not None:
                    actions.append(action)
                elif veto is not None:
                    vetoes.append(veto)

        # Extended parts without a safe Basic equivalent do not produce a
        # scanner opportunity finding, but they still need an explicit veto.
        for index, component in enumerate(board.get("components", [])):
            if str(component.get("part_tier", "")).upper() != "EXTENDED":
                continue
            entity_id = str(component.get("refdes") or f"component[{index}]")
            if entity_id in handled_bom:
                continue
            action, veto = self._plan_bom_swap(board, entity_id, index, locked_refdes)
            if action is not None:
                actions.append(action)
            elif veto is not None:
                vetoes.append(veto)

        self._last_vetoes = vetoes
        return actions

    def run_closed_loop(
        self,
        board: dict[str, Any],
        *,
        executor: BoardMutationExecutor | ExecutorCallback | None = None,
        safety_gate: Any = None,
        max_iterations: int = 3,
        release_token: str | None = None,
    ) -> DfmReport:
        if max_iterations < 0:
            raise ValueError("max_iterations cannot be negative")
        before_scan = self.scanner.scan(board)
        working = deepcopy(board)
        current_scan = before_scan
        applied: list[DfmRepairAction] = []
        skipped: list[SafetyVeto] = []

        if executor is None:
            active_executor: BoardMutationExecutor = JsonBoardMutationExecutor()
        elif callable(executor) and not hasattr(executor, "apply"):
            active_executor = CallbackBoardMutationExecutor(executor)
        else:
            active_executor = cast(BoardMutationExecutor, executor)

        effective_gate = safety_gate or getattr(active_executor, "safety_gate", None)
        token = release_token or getattr(active_executor, "release_token", None)

        for _ in range(max_iterations):
            planned = self.plan_repairs(current_scan, working)
            skipped.extend(self._last_vetoes)
            if not planned:
                break
            actionable: list[DfmRepairAction] = []
            for action in planned:
                if action.action_type == "SWAP_EXTENDED_TO_BASIC" and effective_gate is None:
                    skipped.append(
                        SafetyVeto(
                            action.action_type,
                            action.entity_type,
                            action.entity_id,
                            "BOM swap requires safety_gate verification",
                        )
                    )
                else:
                    actionable.append(action)
            if not actionable:
                break
            if effective_gate is not None:
                approved, verified_token, reason = _gate_decision(
                    effective_gate, actionable, token,
                )
                if not approved:
                    skipped.extend(
                        SafetyVeto(action.action_type, action.entity_type, action.entity_id, reason)
                        for action in actionable
                    )
                    break
                token = verified_token

            result = active_executor.apply(working, actionable, release_token=token)
            if not result.success or result.board is None:
                reason = result.error or "executor rejected the repair batch"
                skipped.extend(
                    SafetyVeto(action.action_type, action.entity_type, action.entity_id, reason)
                    for action in actionable
                )
                skipped.extend(result.skipped_or_vetoed)
                break
            if _netlist_signature(result.board) != _netlist_signature(working):
                skipped.extend(
                    SafetyVeto(action.action_type, action.entity_type, action.entity_id, "netlist connectivity changed")
                    for action in actionable
                )
                break

            after_scan = self.scanner.scan(result.board)
            if _has_new_errors(current_scan, after_scan):
                skipped.extend(
                    SafetyVeto(action.action_type, action.entity_type, action.entity_id, "repair introduced new DFM errors; rolled back")
                    for action in actionable
                )
                break
            if _finding_signature(current_scan) == _finding_signature(after_scan):
                skipped.extend(
                    SafetyVeto(action.action_type, action.entity_type, action.entity_id, "repair made no measurable progress; rolled back")
                    for action in actionable
                )
                break

            working = result.board
            current_scan = after_scan
            applied.extend(result.applied_actions or actionable)
            skipped.extend(result.skipped_or_vetoed)

        feeder_saved = round(
            max(0.0, before_scan.metrics.estimated_feeder_fee_usd - current_scan.metrics.estimated_feeder_fee_usd),
            2,
        )
        return DfmReport(
            board_name=before_scan.board_name,
            before_metrics=before_scan.metrics,
            after_metrics=current_scan.metrics,
            applied_actions=applied,
            skipped_or_vetoed=_unique_vetoes(skipped),
            feeder_fee_saved_usd=feeder_saved,
            drc_clean_after=current_scan.metrics.error_count == 0,
            repaired_board=working,
        )

    @staticmethod
    def _finding_entity(
        board: Mapping[str, Any],
        collection: str,
        finding: DfmFinding,
        index: int | None,
    ) -> dict[str, Any]:
        items = board.get(collection, [])
        if index is not None and 0 <= index < len(items):
            return items[index]
        for item in items:
            entity_id = item.get("id") or item.get("refdes")
            if entity_id is not None and str(entity_id) == finding.entity_id:
                return item
        raise KeyError(f"{collection} entity {finding.entity_id!r} not found")

    def _plan_trace_spacing(
        self,
        board: dict[str, Any],
        finding: DfmFinding,
        index: int | None,
        locked_nets: set[str],
    ) -> tuple[DfmRepairAction | None, SafetyVeto | None]:
        if finding.net in locked_nets:
            return None, SafetyVeto("INCREASE_TRACE_SPACING", "track", finding.entity_id, "net is locked")
        if index is None:
            return None, SafetyVeto("INCREASE_TRACE_SPACING", "track", finding.entity_id, "track index is missing")
        track = board["tracks"][index]
        # Let the lower-index track move first when both sides of a close
        # pair are reported. Moving both from the same snapshot can cancel
        # the intended increase in clearance.
        for other_index in range(index):
            other = board["tracks"][other_index]
            if track.get("net") == other.get("net"):
                continue
            if str(other.get("net")) in locked_nets:
                continue
            if any(to_float(other.get(key)) is None for key in ("x1_mm", "y1_mm", "x2_mm", "y2_mm")):
                continue
            clearance = track_clearance_mm(track, other)
            if clearance is not None and clearance / 0.0254 < 5.5:
                return None, None
        coords = [to_float(track.get(key)) for key in ("x1_mm", "y1_mm", "x2_mm", "y2_mm")]
        geometry = _track_geometry_clearance_mil(board, index)
        if any(value is None for value in coords):
            current = to_float(track.get("clearance_to_nearest_mil"))
            if current is None:
                return None, SafetyVeto("INCREASE_TRACE_SPACING", "track", finding.entity_id, "no coordinates or spacing attribute")
            return self._spacing_action(finding, index, track, current, None), None
        if geometry is None or geometry >= DFM_TRACE_SPACING.repair_target:
            current = to_float(track.get("clearance_to_nearest_mil"))
            if current is None:
                current = geometry
            return self._spacing_action(finding, index, track, current, None), None

        x1, y1, x2, y2 = coords  # type: ignore[misc]
        target = DFM_TRACE_SPACING.repair_target or 5.5
        deficit_mm = max(0.0, target - geometry) * 0.0254
        steps = sorted({round(deficit_mm + 0.02, 6), 0.15, 0.30, 0.60, 1.20})
        candidates: list[tuple[float, dict[str, Any], float]] = []
        for step in steps:
            for dx, dy in _offsets():
                candidate = dict(track)
                candidate.update(
                    x1_mm=x1 + dx * step,
                    y1_mm=y1 + dy * step,
                    x2_mm=x2 + dx * step,
                    y2_mm=y2 + dy * step,
                )
                if not _inside_board(board, candidate["x1_mm"], candidate["y1_mm"], candidate["x2_mm"], candidate["y2_mm"]):
                    continue
                candidate_clearance = self._candidate_track_clearance(board, index, candidate)
                if candidate_clearance is not None and candidate_clearance >= target:
                    candidates.append((step, candidate, candidate_clearance))
        if not candidates:
            return None, SafetyVeto("INCREASE_TRACE_SPACING", "track", finding.entity_id, "no collision-free shift reached 5.5 mil")
        _, candidate, clearance = min(candidates, key=lambda item: (item[0], item[1]["x1_mm"], item[1]["y1_mm"]))
        return self._spacing_action(finding, index, track, geometry, candidate, clearance), None

    @staticmethod
    def _candidate_track_clearance(
        board: Mapping[str, Any], index: int, candidate: Mapping[str, Any],
    ) -> float | None:
        values: list[float] = []
        for other_index, other in enumerate(board.get("tracks", [])):
            if other_index == index or candidate.get("net") == other.get("net"):
                continue
            clearance = track_clearance_mm(candidate, other)
            if clearance is not None:
                values.append(clearance / 0.0254)
        for via in board.get("vias", []):
            if candidate.get("net") == via.get("net"):
                continue
            clearance = track_via_clearance_mm(candidate, via)
            if clearance is not None:
                values.append(clearance / 0.0254)
        return min(values) if values else None

    @staticmethod
    def _spacing_action(
        finding: DfmFinding,
        index: int,
        track: Mapping[str, Any],
        current: float | None,
        candidate: Mapping[str, Any] | None,
        measured: float | None = None,
    ) -> DfmRepairAction:
        payload: dict[str, Any] = {
            "old_clearance_mil": current,
            "new_clearance_mil": round(max(5.5, measured or 0.0), 6),
        }
        if candidate is not None:
            payload.update({key: candidate[key] for key in ("x1_mm", "y1_mm", "x2_mm", "y2_mm")})
        return DfmRepairAction(
            "INCREASE_TRACE_SPACING",
            "track",
            finding.entity_id,
            "Shift trace segment to provide at least 5.5 mil spacing.",
            payload,
            finding.net,
            index,
        )

    def _plan_component_move(
        self,
        board: dict[str, Any],
        finding: DfmFinding,
        index: int | None,
        locked_refdes: set[str],
    ) -> tuple[DfmRepairAction | None, SafetyVeto | None]:
        if finding.entity_id in locked_refdes:
            return None, SafetyVeto("MOVE_COMPONENT_CLEARANCE", "component", finding.entity_id, "component is locked")
        component = self._finding_entity(board, "components", finding, index)
        if bool(component.get("locked")):
            return None, SafetyVeto("MOVE_COMPONENT_CLEARANCE", "component", finding.entity_id, "component is locked")
        if index is not None:
            for other_index in range(index):
                other = board["components"][other_index]
                if other.get("refdes") in locked_refdes or bool(other.get("locked")):
                    continue
                clearance = component_clearance_mm(component, other)
                if clearance is not None and clearance < 0.22:
                    return None, None
        coords = [to_float(component.get(key)) for key in ("x_mm", "y_mm", "width_mm", "height_mm")]
        geometry = _component_geometry_clearance_mm(board, index) if index is not None else None
        if any(value is None for value in coords):
            current = to_float(component.get("clearance_to_nearest_mm"))
            if current is None:
                return None, SafetyVeto("MOVE_COMPONENT_CLEARANCE", "component", finding.entity_id, "no placement geometry or clearance attribute")
            return self._component_move_action(finding, index, current, None), None
        if geometry is None or geometry >= 0.22:
            current = to_float(component.get("clearance_to_nearest_mm"))
            if current is None:
                current = geometry
            return self._component_move_action(finding, index, current, None), None

        x, y, _, _ = coords  # type: ignore[misc]
        target = 0.22
        steps = sorted({round(target - geometry + 0.02, 6), 0.25, 0.50, 1.00, 2.00})
        candidates: list[tuple[float, dict[str, Any], float]] = []
        for step in steps:
            for dx, dy in _offsets():
                candidate = dict(component)
                candidate["x_mm"] = x + dx * step
                candidate["y_mm"] = y + dy * step
                if not _component_inside_board(board, candidate):
                    continue
                clearance = self._candidate_component_clearance(board, index, candidate)
                if clearance is not None and clearance >= target:
                    candidates.append((step, candidate, clearance))
        if not candidates:
            return None, SafetyVeto("MOVE_COMPONENT_CLEARANCE", "component", finding.entity_id, "no collision-free move reached 0.22 mm")
        _, candidate, clearance = min(candidates, key=lambda item: (item[0], item[1]["x_mm"], item[1]["y_mm"]))
        return self._component_move_action(finding, index, geometry, candidate, clearance), None

    @staticmethod
    def _candidate_component_clearance(
        board: Mapping[str, Any], index: int, candidate: Mapping[str, Any],
    ) -> float | None:
        values: list[float] = []
        for other_index, other in enumerate(board.get("components", [])):
            if other_index == index or candidate.get("refdes") == other.get("refdes"):
                continue
            clearance = component_clearance_mm(candidate, other)
            if clearance is not None:
                values.append(clearance)
        return min(values) if values else None

    @staticmethod
    def _component_move_action(
        finding: DfmFinding,
        index: int | None,
        current: float | None,
        candidate: Mapping[str, Any] | None,
        measured: float | None = None,
    ) -> DfmRepairAction:
        payload: dict[str, Any] = {
            "old_clearance_mm": current,
            "new_clearance_mm": round(max(0.22, measured or 0.0), 6),
        }
        if candidate is not None:
            payload.update({"new_x_mm": candidate["x_mm"], "new_y_mm": candidate["y_mm"]})
        return DfmRepairAction(
            "MOVE_COMPONENT_CLEARANCE",
            "component",
            finding.entity_id,
            "Move component to provide at least 0.22 mm clearance.",
            payload,
            entity_index=index,
        )

    def _plan_mask_dam(
        self,
        board: dict[str, Any],
        finding: DfmFinding,
        index: int | None,
        locked_refdes: set[str],
    ) -> tuple[DfmRepairAction | None, SafetyVeto | None]:
        if finding.entity_id in locked_refdes:
            return None, SafetyVeto("ADJUST_SOLDER_MASK_DAM", "component", finding.entity_id, "component is locked")
        component = self._finding_entity(board, "components", finding, index)
        if bool(component.get("locked")):
            return None, SafetyVeto("ADJUST_SOLDER_MASK_DAM", "component", finding.entity_id, "component is locked")
        expansion = to_float(component.get("solder_mask_expansion_mm"))
        dam = to_float(component.get("min_pad_mask_dam_mm"))
        if expansion is None or dam is None:
            return None, SafetyVeto("ADJUST_SOLDER_MASK_DAM", "component", finding.entity_id, "mask expansion or dam is missing")
        minimum_expansion = 0.025
        new_expansion = max(minimum_expansion, expansion - (0.10 - dam) / 2.0 - 0.005)
        new_dam = dam + 2.0 * (expansion - new_expansion)
        if new_dam < 0.10:
            return None, SafetyVeto("ADJUST_SOLDER_MASK_DAM", "component", finding.entity_id, "0.025 mm minimum expansion cannot achieve a 0.10 mm dam")
        return DfmRepairAction(
            "ADJUST_SOLDER_MASK_DAM",
            "component",
            finding.entity_id,
            f"Tighten solder mask expansion from {expansion:g} to {new_expansion:g} mm.",
            {
                "old_expansion_mm": expansion,
                "new_expansion_mm": round(new_expansion, 6),
                "old_mask_dam_mm": dam,
                "new_mask_dam_mm": round(new_dam, 6),
            },
            entity_index=index,
        ), None

    def _plan_via_relocation(
        self,
        board: dict[str, Any],
        via: dict[str, Any],
        finding: DfmFinding,
        index: int | None,
    ) -> tuple[DfmRepairAction | None, SafetyVeto | None]:
        x = to_float(via.get("x_mm"))
        y = to_float(via.get("y_mm"))
        diameter = to_float(via.get("diameter_mm"))
        if x is None or y is None or diameter is None:
            return None, SafetyVeto("CAP_OR_RELOCATE_VIA_IN_PAD", "via", finding.entity_id, "via geometry is incomplete")
        pad_refdes = via.get("pad_refdes", [])
        if isinstance(pad_refdes, str):
            pad_refdes = [pad_refdes]
        pad_component = next(
            (
                component for component in board.get("components", [])
                if component.get("refdes") in pad_refdes
            ),
            None,
        )
        center_x = to_float(pad_component.get("x_mm")) if pad_component else x
        center_y = to_float(pad_component.get("y_mm")) if pad_component else y
        if center_x is None or center_y is None:
            center_x, center_y = x, y
        base_dx, base_dy = x - center_x, y - center_y
        base_length = hypot(base_dx, base_dy)
        if base_length > 1e-9:
            base_dx, base_dy = base_dx / base_length, base_dy / base_length
        else:
            base_dx, base_dy = 1.0, 0.0

        candidates: list[tuple[float, float, float]] = []
        for dx, dy in _offsets():
            # Prefer the direction already pointing away from the pad, then
            # try the remaining deterministic directions.
            alignment = dx * base_dx + dy * base_dy
            if pad_component:
                half_width = to_float(pad_component.get("width_mm"))
                half_height = to_float(pad_component.get("height_mm"))
                if half_width is None or half_height is None:
                    continue
                half_width /= 2.0
                half_height /= 2.0
                tx = half_width / abs(dx) if abs(dx) > 1e-9 else float("inf")
                ty = half_height / abs(dy) if abs(dy) > 1e-9 else float("inf")
                distance = min(tx, ty) + diameter / 2.0 + 0.35
                new_x = center_x + dx * distance
                new_y = center_y + dy * distance
            else:
                distance = diameter / 2.0 + 0.35
                new_x = x + dx * distance
                new_y = y + dy * distance
            if not _inside_board(board, new_x, new_y, new_x, new_y):
                continue
            candidates.append((-alignment, new_x, new_y))
        if not candidates:
            return None, SafetyVeto("CAP_OR_RELOCATE_VIA_IN_PAD", "via", finding.entity_id, "no in-board relocation point was found")
        _, new_x, new_y = min(candidates)
        track_id = f"{finding.entity_id}__dogbone"
        existing_ids = {str(track.get("id")) for track in board.get("tracks", [])}
        suffix = 1
        while track_id in existing_ids:
            track_id = f"{finding.entity_id}__dogbone_{suffix}"
            suffix += 1
        dog_bone = {
            "id": track_id,
            "net": via.get("net"),
            "layer": via.get("layer", "F.Cu"),
            "width_mil": 6.0 if _is_power_net(finding.net) else 5.0,
            "x1_mm": x,
            "y1_mm": y,
            "x2_mm": new_x,
            "y2_mm": new_y,
            "clearance_to_nearest_mil": 5.5,
        }
        return DfmRepairAction(
            "CAP_OR_RELOCATE_VIA_IN_PAD",
            "via",
            finding.entity_id,
            "Relocate via-in-pad 0.35 mm off the pad and add a dog-bone trace.",
            {
                "mode": "RELOCATE",
                "new_x_mm": new_x,
                "new_y_mm": new_y,
                "dog_bone_track": dog_bone,
            },
            finding.net,
            index,
        ), None

    def _plan_bom_swap(
        self,
        board: dict[str, Any],
        entity_id: str,
        index: int | None,
        locked_refdes: set[str],
    ) -> tuple[DfmRepairAction | None, SafetyVeto | None]:
        if entity_id in locked_refdes:
            return None, SafetyVeto("SWAP_EXTENDED_TO_BASIC", "component", entity_id, "component is locked")
        components = board.get("components", [])
        if index is not None and 0 <= index < len(components):
            component = components[index]
        else:
            component = next(
                (
                    item for item in components
                    if str(item.get("refdes") or "") == entity_id
                ),
                None,
            )
        if component is None:
            return None, SafetyVeto("SWAP_EXTENDED_TO_BASIC", "component", entity_id, "component was not found")
        if bool(component.get("locked")):
            return None, SafetyVeto("SWAP_EXTENDED_TO_BASIC", "component", entity_id, "component is locked")
        lcsc_part = str(component.get("lcsc_part", ""))
        mpn = str(component.get("mpn", ""))
        vin_v = to_float(component.get("vin_v"))
        current_a = to_float(component.get("iout_a"))
        ambient = to_float(component.get("ambient_temp_c"))
        vin_v = 5.0 if vin_v is None else vin_v
        current_a = 0.1 if current_a is None else current_a
        ambient = 25.0 if ambient is None else ambient
        candidate = self.parts_solver.find_basic_equivalent(
            lcsc_part,
            mpn,
            vin_v=vin_v,
            required_current_a=current_a,
            ambient_temp_c=ambient,
        )
        source = next(
            (
                part for part in PARTS_CATALOG
                if part.lcsc_part == lcsc_part or (mpn and part.mpn == mpn)
            ),
            None,
        )
        safe, checks, reason = _swap_safety(
            source,
            candidate,
            vin_v=vin_v,
            required_current_a=current_a,
            ambient_temp_c=ambient,
        )
        if not safe or candidate is None:
            return None, SafetyVeto(
                "SWAP_EXTENDED_TO_BASIC",
                "component",
                entity_id,
                reason or "no electrically safe Basic equivalent exists",
            )
        payload: dict[str, Any] = {
            "old_mpn": component.get("mpn"),
            "old_lcsc_part": component.get("lcsc_part"),
            "mpn": candidate.mpn,
            "lcsc_part": candidate.lcsc_part,
            "part_tier": "BASIC",
            "package": candidate.package,
            "unit_price_usd": candidate.unit_price_usd,
            "electrical_checks": checks,
            "estimated_savings_usd": FEEDER_SETUP_FEE_USD,
        }
        return DfmRepairAction(
            "SWAP_EXTENDED_TO_BASIC",
            "component",
            entity_id,
            f"Replace {component.get('mpn') or lcsc_part} with Basic {candidate.mpn}.",
            payload,
            entity_index=index,
        ), None


def _unique_vetoes(vetoes: list[SafetyVeto]) -> list[SafetyVeto]:
    unique: list[SafetyVeto] = []
    seen: set[tuple[str, str, str, str]] = set()
    for veto in vetoes:
        key = (veto.action_type, veto.entity_type, veto.entity_id, veto.reason)
        if key not in seen:
            seen.add(key)
            unique.append(veto)
    return unique


def _has_new_errors(before: DfmScanResult, after: DfmScanResult) -> bool:
    before_errors = {
        (finding.rule_id, finding.entity_type, finding.entity_id)
        for finding in before.findings if finding.severity == "ERROR"
    }
    after_errors = {
        (finding.rule_id, finding.entity_type, finding.entity_id)
        for finding in after.findings if finding.severity == "ERROR"
    }
    return bool(after_errors - before_errors) or after.metrics.error_count > before.metrics.error_count


def _finding_signature(scan: DfmScanResult) -> tuple[tuple[Any, ...], ...]:
    return tuple(
        (
            finding.rule_id,
            finding.severity,
            finding.entity_type,
            finding.entity_id,
            finding.actual,
        )
        for finding in scan.findings
    )
