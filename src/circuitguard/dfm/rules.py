"""JLCPCB-oriented design-for-manufacturing rules and result models."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

Severity = Literal["ERROR", "WARNING", "INFO"]


@dataclass(frozen=True)
class DfmRule:
    """A deterministic DFM rule with error, warning, and repair thresholds."""

    rule_id: str
    description: str
    unit: str
    error_below: float | None = None
    warning_below: float | None = None
    target: float | None = None
    repair_target: float | None = None

    @property
    def minimum(self) -> float | None:
        """Return the hard minimum, when the rule is numeric."""
        return self.error_below


DFM_TRACE_WIDTH = DfmRule(
    rule_id="DFM_TRACE_WIDTH",
    description="Trace width must be at least 3.5 mil; 5.0 mil is recommended.",
    unit="mil",
    error_below=3.5,
    warning_below=5.0,
    target=5.0,
    repair_target=5.0,
)
DFM_TRACE_SPACING = DfmRule(
    rule_id="DFM_TRACE_SPACING",
    description="Trace-to-trace and trace-to-pad spacing must be at least 5.0 mil.",
    unit="mil",
    error_below=5.0,
    target=5.0,
    repair_target=5.5,
)
DFM_COMPONENT_CLEARANCE = DfmRule(
    rule_id="DFM_COMPONENT_CLEARANCE",
    description=(
        "Component body/courtyard clearance must be at least 0.15 mm; "
        "0.20 mm is recommended and 0.22 mm is the repair target."
    ),
    unit="mm",
    error_below=0.15,
    warning_below=0.20,
    target=0.22,
    repair_target=0.22,
)
DFM_SOLDER_MASK_DAM = DfmRule(
    rule_id="DFM_SOLDER_MASK_DAM",
    description="Pad-to-pad solder mask dam must be at least 0.10 mm.",
    unit="mm",
    error_below=0.10,
    target=0.10,
    repair_target=0.10,
)
DFM_SILKSCREEN_TO_PAD = DfmRule(
    rule_id="DFM_SILKSCREEN_TO_PAD",
    description=(
        "Silkscreen-to-exposed-pad clearance must be at least 0.15 mm; "
        "0.20 mm is the target."
    ),
    unit="mm",
    error_below=0.15,
    warning_below=0.20,
    target=0.20,
    repair_target=0.20,
)
DFM_VIA_IN_PAD_POFV = DfmRule(
    rule_id="DFM_VIA_IN_PAD_POFV",
    description=(
        "Uncapped via-in-pad is a POFV hazard, especially for 0.20-0.40 mm "
        "drills and any uncapped via intersecting an SMD pad."
    ),
    unit="",
)
DFM_BOM_EXTENDED_PART = DfmRule(
    rule_id="DFM_BOM_EXTENDED_PART",
    description=(
        "An Extended part has an electrically safe JLCPCB Basic drop-in "
        "equivalent and can avoid the $3.00 feeder setup fee."
    ),
    unit="USD",
    target=0.0,
)

JLCPCB_RULES: dict[str, DfmRule] = {
    rule.rule_id: rule
    for rule in (
        DFM_TRACE_WIDTH,
        DFM_TRACE_SPACING,
        DFM_COMPONENT_CLEARANCE,
        DFM_SOLDER_MASK_DAM,
        DFM_SILKSCREEN_TO_PAD,
        DFM_VIA_IN_PAD_POFV,
        DFM_BOM_EXTENDED_PART,
    )
}

FEEDER_SETUP_FEE_USD = 3.0


@dataclass
class DfmFinding:
    """One rule violation or manufacturing-cost opportunity."""

    rule_id: str
    severity: Severity
    message: str
    entity_type: str
    entity_id: str
    net: str | None = None
    actual: float | None = None
    threshold: float | None = None
    target: float | None = None
    recommendation: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DfmMetrics:
    """Quantitative DFM summary for a board snapshot."""

    total_findings: int = 0
    error_count: int = 0
    warning_count: int = 0
    extended_parts_count: int = 0
    unique_extended_parts_count: int = 0
    estimated_feeder_fee_usd: float = 0.0
    min_trace_width_mil: float | None = None
    min_trace_spacing_mil: float | None = None
    min_component_clearance_mm: float | None = None
    min_solder_mask_dam_mm: float | None = None
    min_silkscreen_to_pad_mm: float | None = None
    uncapped_via_in_pad_count: int = 0
    dfm_score_0_100: int = 100

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
