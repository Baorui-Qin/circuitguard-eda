"""Deterministic DFM scanning for JSON-like board snapshots."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields, is_dataclass
from math import hypot
from typing import Any, Mapping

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
    DfmRule,
    Severity,
)

NetlistEdge = list[Any] | dict[str, Any]


@dataclass
class BoardSnapshot:
    """Normalized board data accepted by :class:`DfmScanner`."""

    board_name: str = ""
    width_mm: float | None = None
    height_mm: float | None = None
    locked_nets: list[str] = field(default_factory=list)
    locked_refdes: list[str] = field(default_factory=list)
    tracks: list[dict[str, Any]] = field(default_factory=list)
    components: list[dict[str, Any]] = field(default_factory=list)
    vias: list[dict[str, Any]] = field(default_factory=list)
    netlist_edges: list[NetlistEdge] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "BoardSnapshot":
        known = {item.name for item in fields(cls)}
        values = {key: value for key, value in data.items() if key in known}
        return cls(**values)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DfmScanResult:
    """Findings and metrics produced by one deterministic scan."""

    board_name: str
    findings: list[DfmFinding]
    metrics: DfmMetrics

    @property
    def drc_clean(self) -> bool:
        return self.metrics.error_count == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "board_name": self.board_name,
            "findings": [finding.to_dict() for finding in self.findings],
            "metrics": self.metrics.to_dict(),
        }


def to_float(value: Any) -> float | None:
    """Return a finite float, or ``None`` for missing/invalid values."""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if result != result or result in (float("inf"), float("-inf")):
        return None
    return result


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return False


def _point_segment_distance_mm(
    px: float, py: float, x1: float, y1: float, x2: float, y2: float,
) -> float:
    dx = x2 - x1
    dy = y2 - y1
    length_sq = dx * dx + dy * dy
    if length_sq == 0:
        return hypot(px - x1, py - y1)
    t = ((px - x1) * dx + (py - y1) * dy) / length_sq
    t = max(0.0, min(1.0, t))
    return hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _cross(ax: float, ay: float, bx: float, by: float) -> float:
    return ax * by - ay * bx


def _on_segment(
    ax: float, ay: float, bx: float, by: float, px: float, py: float,
) -> bool:
    return (
        min(ax, bx) - 1e-12 <= px <= max(ax, bx) + 1e-12
        and min(ay, by) - 1e-12 <= py <= max(ay, by) + 1e-12
    )


def _segments_intersect(
    ax: float, ay: float, bx: float, by: float,
    cx: float, cy: float, dx: float, dy: float,
) -> bool:
    ab_x, ab_y = bx - ax, by - ay
    cd_x, cd_y = dx - cx, dy - cy
    c1 = _cross(ab_x, ab_y, cx - ax, cy - ay)
    c2 = _cross(ab_x, ab_y, dx - ax, dy - ay)
    c3 = _cross(cd_x, cd_y, ax - cx, ay - cy)
    c4 = _cross(cd_x, cd_y, bx - cx, by - cy)
    if ((c1 > 0 and c2 < 0) or (c1 < 0 and c2 > 0)) and (
        (c3 > 0 and c4 < 0) or (c3 < 0 and c4 > 0)
    ):
        return True
    return (
        (abs(c1) <= 1e-12 and _on_segment(ax, ay, bx, by, cx, cy))
        or (abs(c2) <= 1e-12 and _on_segment(ax, ay, bx, by, dx, dy))
        or (abs(c3) <= 1e-12 and _on_segment(cx, cy, dx, dy, ax, ay))
        or (abs(c4) <= 1e-12 and _on_segment(cx, cy, dx, dy, bx, by))
    )


def segment_distance_mm(a: Mapping[str, Any], b: Mapping[str, Any]) -> float | None:
    """Return centerline distance between two track segments."""
    a_values = [to_float(a.get(key)) for key in ("x1_mm", "y1_mm", "x2_mm", "y2_mm")]
    b_values = [to_float(b.get(key)) for key in ("x1_mm", "y1_mm", "x2_mm", "y2_mm")]
    if any(value is None for value in a_values + b_values):
        return None
    ax, ay, bx, by = a_values  # type: ignore[misc]
    cx, cy, dx, dy = b_values  # type: ignore[misc]
    if _segments_intersect(ax, ay, bx, by, cx, cy, dx, dy):
        return 0.0
    return min(
        _point_segment_distance_mm(ax, ay, cx, cy, dx, dy),
        _point_segment_distance_mm(bx, by, cx, cy, dx, dy),
        _point_segment_distance_mm(cx, cy, ax, ay, bx, by),
        _point_segment_distance_mm(dx, dy, ax, ay, bx, by),
    )


def track_clearance_mm(a: Mapping[str, Any], b: Mapping[str, Any]) -> float | None:
    """Return edge-to-edge clearance between two track segments."""
    distance = segment_distance_mm(a, b)
    if distance is None:
        return None
    a_width = to_float(a.get("width_mil"))
    b_width = to_float(b.get("width_mil"))
    if a_width is None or b_width is None:
        return None
    return distance - (a_width + b_width) * 0.0254 / 2.0


def track_via_clearance_mm(track: Mapping[str, Any], via: Mapping[str, Any]) -> float | None:
    """Return track-edge to via-annular-ring clearance."""
    track_values = [to_float(track.get(key)) for key in ("x1_mm", "y1_mm", "x2_mm", "y2_mm")]
    via_x = to_float(via.get("x_mm"))
    via_y = to_float(via.get("y_mm"))
    track_width = to_float(track.get("width_mil"))
    via_diameter = to_float(via.get("diameter_mm"))
    if (
        any(value is None for value in track_values)
        or via_x is None or via_y is None or track_width is None or via_diameter is None
    ):
        return None
    x1, y1, x2, y2 = track_values  # type: ignore[misc]
    centerline = _point_segment_distance_mm(via_x, via_y, x1, y1, x2, y2)
    return centerline - track_width * 0.0254 / 2.0 - via_diameter / 2.0


def _rectangle(component: Mapping[str, Any]) -> tuple[float, float, float, float] | None:
    values = [
        to_float(component.get(key))
        for key in ("x_mm", "y_mm", "width_mm", "height_mm")
    ]
    if any(value is None for value in values):
        return None
    x, y, width, height = values  # type: ignore[misc]
    if width < 0 or height < 0:
        return None
    return x, y, width, height


def component_clearance_mm(a: Mapping[str, Any], b: Mapping[str, Any]) -> float | None:
    """Return edge-to-edge clearance between axis-aligned component bodies."""
    a_rect = _rectangle(a)
    b_rect = _rectangle(b)
    if a_rect is None or b_rect is None:
        return None
    if a.get("layer") != b.get("layer"):
        return None
    ax, ay, aw, ah = a_rect
    bx, by, bw, bh = b_rect
    gap_x = max(0.0, abs(ax - bx) - (aw + bw) / 2.0)
    gap_y = max(0.0, abs(ay - by) - (ah + bh) / 2.0)
    return hypot(gap_x, gap_y)


def _snapshot(board: dict[str, Any] | BoardSnapshot) -> BoardSnapshot:
    if isinstance(board, BoardSnapshot):
        return board
    if is_dataclass(board) and not isinstance(board, dict):
        board = asdict(board)
    if not isinstance(board, Mapping):
        raise TypeError("board must be a mapping or BoardSnapshot")
    normalized = dict(board)
    normalized.setdefault("board_name", "")
    for key in ("locked_nets", "locked_refdes", "tracks", "components", "vias", "netlist_edges"):
        value = normalized.get(key, [])
        normalized[key] = list(value) if isinstance(value, (list, tuple)) else []
    return BoardSnapshot.from_dict(normalized)


def _entity_id(item: Mapping[str, Any], collection: str, index: int) -> str:
    value = item.get("id") or item.get("refdes")
    return str(value) if value not in (None, "") else f"{collection}[{index}]"


def _severity(rule: DfmRule, actual: float) -> Severity | None:
    if rule.error_below is not None and actual < rule.error_below:
        return "ERROR"
    if rule.warning_below is not None and actual < rule.warning_below:
        return "WARNING"
    return None


def _numeric_finding(
    findings: list[DfmFinding],
    *,
    rule: DfmRule,
    entity_type: str,
    entity_id: str,
    index: int,
    net: str | None,
    candidates: list[tuple[float, str]],
    recommendation: str,
) -> float | None:
    if not candidates:
        return None
    actual, _ = min(candidates, key=lambda candidate: candidate[0])
    severity = _severity(rule, actual)
    if severity is not None:
        threshold = rule.error_below if severity == "ERROR" else rule.warning_below
        findings.append(
            DfmFinding(
                rule_id=rule.rule_id,
                severity=severity,
                message=(
                    f"{entity_type} {entity_id} {rule.description} "
                    f"Measured {actual:.4g} {rule.unit}."
                ),
                entity_type=entity_type,
                entity_id=entity_id,
                net=net,
                actual=round(actual, 6),
                threshold=threshold,
                target=rule.repair_target if rule.repair_target is not None else rule.target,
                recommendation=recommendation,
                metadata={
                    "index": index,
                    "sources": sorted({source for _, source in candidates}),
                },
            )
        )
    return actual


class DfmScanner:
    """Scan board geometry, explicit DFM attributes, vias, and BOM cost."""

    def __init__(self, parts_solver: BasicPartsSolver | None = None) -> None:
        self.parts_solver = parts_solver or BasicPartsSolver()

    def scan(self, board: dict[str, Any] | BoardSnapshot) -> DfmScanResult:
        snapshot = _snapshot(board)
        findings: list[DfmFinding] = []
        min_trace_width: float | None = None
        min_trace_spacing: float | None = None
        min_component_clearance: float | None = None
        min_mask_dam: float | None = None
        min_silkscreen: float | None = None

        tracks = snapshot.tracks
        components = snapshot.components
        vias = snapshot.vias

        for index, track in enumerate(tracks):
            entity_id = _entity_id(track, "track", index)
            net = str(track["net"]) if track.get("net") is not None else None
            width = to_float(track.get("width_mil"))
            if width is not None:
                min_trace_width = width if min_trace_width is None else min(min_trace_width, width)
                _numeric_finding(
                    findings,
                    rule=DFM_TRACE_WIDTH,
                    entity_type="track",
                    entity_id=entity_id,
                    index=index,
                    net=net,
                    candidates=[(width, "width_mil")],
                    recommendation=f"Widen to at least {DFM_TRACE_WIDTH.target:g} mil.",
                )

            spacing_candidates: list[tuple[float, str]] = []
            explicit_spacing = to_float(track.get("clearance_to_nearest_mil"))
            if explicit_spacing is not None:
                spacing_candidates.append((explicit_spacing, "clearance_to_nearest_mil"))
            for other_index, other in enumerate(tracks):
                if other_index == index or track.get("net") == other.get("net"):
                    continue
                clearance = track_clearance_mm(track, other)
                if clearance is not None:
                    spacing_candidates.append((clearance / 0.0254, f"track[{other_index}]"))
            for via_index, via in enumerate(vias):
                if track.get("net") == via.get("net"):
                    continue
                clearance = track_via_clearance_mm(track, via)
                if clearance is not None:
                    spacing_candidates.append((clearance / 0.0254, f"via[{via_index}]"))
            measured_spacing = _numeric_finding(
                findings,
                rule=DFM_TRACE_SPACING,
                entity_type="track",
                entity_id=entity_id,
                index=index,
                net=net,
                candidates=spacing_candidates,
                recommendation="Increase edge-to-edge spacing to at least 5.5 mil.",
            )
            if measured_spacing is not None:
                min_trace_spacing = (
                    measured_spacing if min_trace_spacing is None
                    else min(min_trace_spacing, measured_spacing)
                )

        for index, component in enumerate(components):
            entity_id = _entity_id(component, "component", index)
            clearance_candidates: list[tuple[float, str]] = []
            explicit_clearance = to_float(component.get("clearance_to_nearest_mm"))
            if explicit_clearance is not None:
                clearance_candidates.append((explicit_clearance, "clearance_to_nearest_mm"))
            for other_index, other in enumerate(components):
                if other_index == index or component.get("refdes") == other.get("refdes"):
                    continue
                clearance = component_clearance_mm(component, other)
                if clearance is not None:
                    clearance_candidates.append((clearance, f"component[{other_index}]"))
            measured_clearance = _numeric_finding(
                findings,
                rule=DFM_COMPONENT_CLEARANCE,
                entity_type="component",
                entity_id=entity_id,
                index=index,
                net=None,
                candidates=clearance_candidates,
                recommendation="Move the component to provide at least 0.22 mm clearance.",
            )
            if measured_clearance is not None:
                min_component_clearance = (
                    measured_clearance if min_component_clearance is None
                    else min(min_component_clearance, measured_clearance)
                )

            mask_dam = to_float(component.get("min_pad_mask_dam_mm"))
            if mask_dam is not None:
                min_mask_dam = mask_dam if min_mask_dam is None else min(min_mask_dam, mask_dam)
                _numeric_finding(
                    findings,
                    rule=DFM_SOLDER_MASK_DAM,
                    entity_type="component",
                    entity_id=entity_id,
                    index=index,
                    net=None,
                    candidates=[(mask_dam, "min_pad_mask_dam_mm")],
                    recommendation="Tighten solder mask expansion to obtain a 0.10 mm dam.",
                )

            silkscreen = to_float(component.get("silkscreen_to_pad_mm"))
            if silkscreen is not None:
                min_silkscreen = (
                    silkscreen if min_silkscreen is None else min(min_silkscreen, silkscreen)
                )
                _numeric_finding(
                    findings,
                    rule=DFM_SILKSCREEN_TO_PAD,
                    entity_type="component",
                    entity_id=entity_id,
                    index=index,
                    net=None,
                    candidates=[(silkscreen, "silkscreen_to_pad_mm")],
                    recommendation="Offset the silkscreen label to provide 0.20 mm clearance.",
                )

        uncapped_via_in_pad_count = 0
        for index, via in enumerate(vias):
            in_pad = _as_bool(via.get("in_pad")) or _as_bool(via.get("via_in_pad"))
            via_mode = str(via.get("via_mode", "")).upper()
            capped = _as_bool(via.get("capped")) or (
                "CAPPED" in via_mode and "UNCAPPED" not in via_mode
            )
            if not in_pad or capped:
                continue
            uncapped_via_in_pad_count += 1
            drill = to_float(via.get("drill_mm"))
            entity_id = _entity_id(via, "via", index)
            net = str(via["net"]) if via.get("net") is not None else None
            in_critical_range = drill is not None and 0.20 <= drill <= 0.40
            findings.append(
                DfmFinding(
                    rule_id=DFM_VIA_IN_PAD_POFV.rule_id,
                    severity="ERROR",
                    message=(
                        f"via {entity_id} is an uncapped via-in-pad POFV hazard"
                        + (f" with a {drill:g} mm drill." if drill is not None else ".")
                    ),
                    entity_type="via",
                    entity_id=entity_id,
                    net=net,
                    actual=drill,
                    threshold=0.20 if in_critical_range else None,
                    target=None,
                    recommendation="Cap the via or relocate it with a dog-bone trace.",
                    metadata={
                        "index": index,
                        "in_critical_drill_range": in_critical_range,
                        "pad_refdes": via.get("pad_refdes", []),
                        "via_mode": via.get("via_mode"),
                    },
                )
            )

        extended_parts: list[dict[str, Any]] = []
        for index, component in enumerate(components):
            if str(component.get("part_tier", "")).upper() != "EXTENDED":
                continue
            extended_parts.append(component)
            lcsc_part = str(component.get("lcsc_part", ""))
            mpn = str(component.get("mpn", ""))
            if not lcsc_part and not mpn:
                continue
            vin_v = to_float(component.get("vin_v"))
            current_a = to_float(component.get("iout_a"))
            ambient = to_float(component.get("ambient_temp_c"))
            candidate = self.parts_solver.find_basic_equivalent(
                lcsc_part,
                mpn,
                vin_v=5.0 if vin_v is None else vin_v,
                required_current_a=0.1 if current_a is None else current_a,
                ambient_temp_c=25.0 if ambient is None else ambient,
            )
            if candidate is None or candidate.part_tier != "BASIC":
                continue
            entity_id = _entity_id(component, "component", index)
            findings.append(
                DfmFinding(
                    rule_id=DFM_BOM_EXTENDED_PART.rule_id,
                    severity="WARNING",
                    message=(
                        f"Extended part {entity_id} ({component.get('mpn') or lcsc_part}) "
                        f"has Basic drop-in equivalent {candidate.mpn} ({candidate.lcsc_part})."
                    ),
                    entity_type="component",
                    entity_id=entity_id,
                    net=None,
                    actual=FEEDER_SETUP_FEE_USD,
                    threshold=FEEDER_SETUP_FEE_USD,
                    target=0.0,
                    recommendation="Replace with the Basic equivalent after safety verification.",
                    metadata={
                        "index": index,
                        "candidate_lcsc_part": candidate.lcsc_part,
                        "candidate_mpn": candidate.mpn,
                        "candidate_package": candidate.package,
                        "estimated_savings_usd": FEEDER_SETUP_FEE_USD,
                    },
                )
            )

        unique_extended = {
            str(component.get("lcsc_part") or component.get("mpn") or component.get("refdes") or index)
            for index, component in enumerate(extended_parts)
        }
        error_count = sum(finding.severity == "ERROR" for finding in findings)
        warning_count = sum(finding.severity == "WARNING" for finding in findings)
        metrics = DfmMetrics(
            total_findings=len(findings),
            error_count=error_count,
            warning_count=warning_count,
            extended_parts_count=len(extended_parts),
            unique_extended_parts_count=len(unique_extended),
            estimated_feeder_fee_usd=round(len(unique_extended) * FEEDER_SETUP_FEE_USD, 2),
            min_trace_width_mil=_rounded(min_trace_width),
            min_trace_spacing_mil=_rounded(min_trace_spacing),
            min_component_clearance_mm=_rounded(min_component_clearance),
            min_solder_mask_dam_mm=_rounded(min_mask_dam),
            min_silkscreen_to_pad_mm=_rounded(min_silkscreen),
            uncapped_via_in_pad_count=uncapped_via_in_pad_count,
            dfm_score_0_100=max(0, 100 - error_count * 10 - warning_count * 3),
        )
        return DfmScanResult(snapshot.board_name, findings, metrics)


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 6)
