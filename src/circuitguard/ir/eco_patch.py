"""Typed, ordered engineering change operations. Wire tags use snake_case."""

from dataclasses import dataclass, field
from typing import Any, Literal, Self

from .canonical import _Model, _choice, _digest, _orientation, _unique, sha256_digest
from .circuit_ir import ComponentIR, Layer, NetIR, NetNode, PowerRailSpec


@dataclass
class ReplacePart(_Model):
    op_type: Literal["replace_part"] = field(default="replace_part", init=False)
    refdes: str
    from_mpn: str
    to_mpn: str
    to_lcsc_part: str | None = field(default=None, kw_only=True)
    to_footprint: str
    to_package: str
    pin_mapping: dict[str, str]
    layer: Layer = Layer.TOP
    rotation_deg: float = 0.0
    pin_1_quadrant: str = "Q2"
    chirality: str = "CCW"
    ratings: dict[str, Any] = field(default_factory=dict)
    evidence_ids: list[str] = field(default_factory=list)
    rationale: str = ""

    def __post_init__(self):
        super().__post_init__()
        _orientation(self.pin_1_quadrant, self.chirality)


@dataclass
class PinRemap(_Model):
    op_type: Literal["pin_remap"] = field(default="pin_remap", init=False)
    refdes: str
    pin_mapping: dict[str, str]
    net_assignments: dict[str, str]
    preserve_locked_nets: bool = True
    rationale: str = ""


@dataclass
class AddModuleInterface(_Model):
    op_type: Literal["add_module_interface"] = field(default="add_module_interface", init=False)
    module_id: str
    interface_type: str
    new_components: list[ComponentIR] = field(default_factory=list)
    new_nets: list[NetIR] = field(default_factory=list)
    net_connections: dict[str, list[NetNode]] = field(default_factory=dict)
    power_rails: list[PowerRailSpec] = field(default_factory=list)
    rationale: str = ""
    evidence_ids: list[str] = field(default_factory=list)

    def __post_init__(self):
        super().__post_init__()
        _unique("new_components", (c.refdes for c in self.new_components))
        _unique("new_nets", (n.name for n in self.new_nets))
        _unique("power_rails", (r.rail_name for r in self.power_rails))


@dataclass
class UpdatePassive(_Model):
    op_type: Literal["update_passive"] = field(default="update_passive", init=False)
    refdes: str
    new_value: str
    new_lcsc_part: str | None = None
    new_package: str | None = None
    tolerance_pct: float | None = None
    voltage_rating_v: float | None = None
    dc_bias_v: float | None = None
    derated_value: float | None = None
    unit: str | None = None
    evidence_ids: list[str] = field(default_factory=list)
    rationale: str = ""

    def __post_init__(self):
        super().__post_init__()
        for name in ("tolerance_pct", "voltage_rating_v", "derated_value"):
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError(f"{name} must be non-negative")


@dataclass
class NeedEvidence(_Model):
    op_type: Literal["need_evidence"] = field(default="need_evidence", init=False)
    claim_id: str
    parameter: str
    target_part: str
    required_qualifier: str
    required_guarantee_class: str
    required_conditions: dict[str, Any]
    observed_guarantee_class: str | None = field(default=None, kw_only=True)
    reason: str
    suggested_action: str

    def __post_init__(self):
        super().__post_init__()
        _choice("required_qualifier", self.required_qualifier, ("MIN", "MAX"))
        _choice("required_guarantee_class", self.required_guarantee_class,
                ("GUARANTEED", "DERIVED_GUARANTEED"))
        if self.observed_guarantee_class is not None:
            _choice("observed_guarantee_class", self.observed_guarantee_class,
                    ("GUARANTEED", "DERIVED_GUARANTEED", "TYPICAL_ONLY", "UNKNOWN"))


EcoOp = ReplacePart | PinRemap | AddModuleInterface | UpdatePassive | NeedEvidence
_OP_TYPES = {cls.op_type: cls for cls in (
    ReplacePart, PinRemap, AddModuleInterface, UpdatePassive, NeedEvidence
)}


def eco_op_from_dict(data: dict[str, Any]) -> EcoOp:
    if not isinstance(data, dict):
        raise TypeError("ECO operation must be an object")
    tag = data.get("op_type")
    if not isinstance(tag, str) or tag not in _OP_TYPES:
        raise ValueError(f"missing or unknown ECO op_type: {tag!r}")
    return _OP_TYPES[tag].from_dict(data)


@dataclass
class EcoPatch(_Model):
    patch_id: str
    project_id: str
    baseline_digest: str
    operations: list[EcoOp]
    author: str = "circuitguard"
    summary: str = ""
    evidence_bundle_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        super().__post_init__()
        _digest("baseline_digest", self.baseline_digest)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        if isinstance(data, dict) and isinstance(data.get("operations"), list):
            data = {**data, "operations": [eco_op_from_dict(op) for op in data["operations"]]}
        return super().from_dict(data)

    def compute_digest(self) -> str:
        return sha256_digest(self)
