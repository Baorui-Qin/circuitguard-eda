"""Datasheet evidence, operating envelopes and source provenance."""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from ..ir.canonical import _Model, _digest, _orientation, _unique


class Qualifier(str, Enum):
    MIN = "MIN"
    TYP = "TYP"
    MAX = "MAX"


class GuaranteeClass(str, Enum):
    GUARANTEED = "GUARANTEED"
    DERIVED_GUARANTEED = "DERIVED_GUARANTEED"
    TYPICAL_ONLY = "TYPICAL_ONLY"
    UNKNOWN = "UNKNOWN"


_Condition = float | tuple[float, float] | list[float] | None
_DIMENSIONS = ("temp_c", "vin_v", "iout_a", "dc_bias_v", "freq_hz")


@dataclass
class OperatingConditions(_Model):
    temp_c: _Condition = None
    vin_v: _Condition = None
    iout_a: _Condition = None
    dc_bias_v: _Condition = None
    freq_hz: _Condition = None
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        super().__post_init__()
        for name in _DIMENSIONS:
            value = getattr(self, name)
            if isinstance(value, (list, tuple)):
                if len(value) != 2 or value[0] > value[1]:
                    raise ValueError(f"{name}: expected a [minimum, maximum] range")
                setattr(self, name, tuple(value))

    def covers(self, required: "OperatingConditions") -> tuple[bool, list[str]]:
        """Check inclusive containment on each requested dimension; extra is metadata."""
        if not isinstance(required, OperatingConditions):
            raise TypeError("required must be OperatingConditions")
        reasons = []
        for name in _DIMENSIONS:
            want, have = getattr(required, name), getattr(self, name)
            if want is None:
                continue
            if have is None:
                reasons.append(f"{name}: missing evidence for {want}")
                continue
            lo, hi = have if isinstance(have, tuple) else (have, have)
            req_lo, req_hi = want if isinstance(want, tuple) else (want, want)
            if lo > req_lo or hi < req_hi:
                reasons.append(f"{name}: {have} does not cover {want}")
        return not reasons, reasons


@dataclass
class EvidenceProvenance(_Model):
    doc_sha256: str
    revision: str
    page: int
    table_id: str
    column_path: list[str]
    bbox: tuple[float, float, float, float]
    raw_quote: str
    footnotes: list[str]
    extractor: str
    crosscheck: str

    def __post_init__(self):
        super().__post_init__()
        _digest("doc_sha256", self.doc_sha256)
        if self.page < 1:
            raise ValueError("page must be at least 1")
        if not self.column_path:
            raise ValueError("column_path must not be empty")


@dataclass
class ParameterEvidence(_Model):
    evidence_id: str
    mpn: str
    parameter: str
    value: float
    unit: str
    qualifier: Qualifier
    guarantee_class: GuaranteeClass
    conditions: OperatingConditions
    provenance: EvidenceProvenance
    applies_to_variants: list[str] = field(default_factory=list)
    footnote_flags: list[str] = field(default_factory=list)
    derivation_notes: str | None = None


@dataclass
class DatasheetPinEntry(_Model):
    pin_number: str
    pin_name: str
    function: str
    pin_type: str = "IO"


@dataclass
class DatasheetPackageTable(_Model):
    mpn: str
    package: str
    pin_count: int
    pin_1_quadrant: str
    chirality: str
    pins: list[DatasheetPinEntry]
    provenance: EvidenceProvenance

    def __post_init__(self):
        super().__post_init__()
        _orientation(self.pin_1_quadrant, self.chirality)
        if self.pin_count < 1 or self.pin_count != len(self.pins):
            raise ValueError("pin_count must be positive and match the number of pins")
        _unique("pins", (p.pin_number for p in self.pins))


@dataclass
class EvidenceBundle(_Model):
    bundle_id: str
    mpn: str
    parameters: list[ParameterEvidence] = field(default_factory=list)
    package_tables: list[DatasheetPackageTable] = field(default_factory=list)

    def __post_init__(self):
        super().__post_init__()
        _unique("parameters", (p.evidence_id for p in self.parameters))
