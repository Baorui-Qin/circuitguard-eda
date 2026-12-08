"""Admission of part-specific, guaranteed bounds over an operating envelope."""

from dataclasses import dataclass
from math import isfinite
import operator
import re

from circuitguard.contracts import (
    CheckRecord, GuaranteeClass, OperatingConditions, ParameterEvidence, Qualifier,
    VerdictStatus,
)
from circuitguard.ir import NeedEvidence


EvidenceResult = tuple[VerdictStatus, list[CheckRecord], list[str], list[NeedEvidence]]
CheckResult = tuple[VerdictStatus, list[CheckRecord], list[str]]
_COMPARE = {"<=": operator.le, ">=": operator.ge, "<": operator.lt, ">": operator.gt}
_GUARANTEED = {GuaranteeClass.GUARANTEED, GuaranteeClass.DERIVED_GUARANTEED}
_WEAK = {"sample_characterization_only", "not_production_tested", "engineering_sample_only",
         "typ_curve_only", "unverified_continuation"}


@dataclass(frozen=True)
class ClaimSpec:
    claim_id: str
    mpn: str
    parameter: str
    required_qualifier: Qualifier
    limit_value: float
    comparator: str
    required_conditions: OperatingConditions
    unit: str = ""
    target_refdes: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "required_qualifier", Qualifier(self.required_qualifier))
        if self.required_qualifier == Qualifier.TYP or self.comparator not in _COMPARE:
            raise ValueError("expected MIN or MAX and a supported comparison")
        if not isfinite(self.limit_value):
            raise ValueError("claim limit must be finite")


def variant_problem(ev: ParameterEvidence, mpn: str) -> str:
    if ev.mpn != mpn or (ev.applies_to_variants and mpn not in ev.applies_to_variants):
        return f"{ev.evidence_id}: variant mismatch for {mpn} ({ev.mpn}, {ev.applies_to_variants})"
    for flag in ev.footnote_flags:
        if any(tag in flag.lower() for tag in (
            "adjacent_variant", "variant_mismatch", "different_variant", "cross_page_mismatch"
        )):
            return f"{ev.evidence_id}: variant attribution flag {flag}"
    return variant_footnote(ev.provenance.footnotes, mpn)


def variant_footnote(notes: list[str], mpn: str) -> str:
    for note in notes:
        if re.search(r"\b(?:not (?:applicable |apply )?to|not for|excludes?|excluding)\s+"
                     + re.escape(mpn) + r"(?![\w-])", note, re.I):
            return f"{mpn}: variant expressly excluded: {note}"
        if re.search(r"\b(adjacent|different|other|another|previous|next)\s+(?:part\s+)?"
                     r"(variant|suffix|part number)\b", note, re.I):
            return f"{mpn}: variant footnote: {note}"
        only = re.search(r"\b(?:only applies to|applies only to|only for|applies to|belongs to|"
                         r"carried over from|for)\s+"
                         r"(?:(?:the|suffix|variant)\s+)*([\w.-]+)", note, re.I)
        if only:
            part = only[1].rstrip(".")
            is_part = part[0:1].isalpha() and any(c.isdigit() for c in part)
            suffix = part.startswith("-") or re.search(r"\bsuffix\b", note, re.I)
            if (suffix and not mpn.endswith(part)) or (not suffix and is_part and part != mpn):
                return f"{mpn}: variant footnote: {note}"
    return ""


def guarantee_problem(ev: ParameterEvidence) -> str:
    flags = _WEAK.intersection(s.lower() for s in ev.footnote_flags)
    if flags:
        return "non-guaranteed footnote: " + ", ".join(sorted(flags))
    for note in ev.provenance.footnotes:
        if re.search(r"\b(?:not production[- ]tested|(?:sample )?characteri[sz]ation only|"
                     r"engineering samples? only|typical (?:curves? )?only)\b", note, re.I):
            return f"non-guaranteed footnote: {note}"
    if ev.guarantee_class not in _GUARANTEED or ev.qualifier == Qualifier.TYP:
        return f"{ev.qualifier.value}/{ev.guarantee_class.value} is not a guaranteed bound"
    return ""


def admitted(claim: ClaimSpec, evidence_items: list[ParameterEvidence]
             ) -> tuple[list[ParameterEvidence], list[str]]:
    usable: list[ParameterEvidence] = []
    rejected: list[str] = []
    for ev in evidence_items:
        if ev.parameter != claim.parameter:
            continue
        reason = variant_problem(ev, claim.mpn) or guarantee_problem(ev)
        if not reason and ev.qualifier != claim.required_qualifier:
            reason = f"requires {claim.required_qualifier.value}, found {ev.qualifier.value}"
        if not reason and claim.unit and ev.unit != claim.unit:
            reason = f"expected unit {claim.unit}, found {ev.unit}"
        if not reason:
            _, gaps = ev.conditions.covers(claim.required_conditions)
            reason = "; ".join(gaps)
        if reason:
            rejected.append(f"{ev.evidence_id}: {reason}")
            continue
        usable.append(ev)
    return usable, rejected


def evaluate_claim(claim: ClaimSpec, evidence_items: list[ParameterEvidence]) -> EvidenceResult:
    checks: list[CheckRecord] = []
    violations: list[str] = []
    usable, rejected = admitted(claim, evidence_items)
    for ev in usable:
        ok = _COMPARE[claim.comparator](ev.value, claim.limit_value)
        status = VerdictStatus.PASS if ok else VerdictStatus.FAIL
        message = (f"{claim.mpn} {claim.parameter}: {ev.value} {ev.unit}; "
                   f"required {claim.comparator} {claim.limit_value} ({ev.evidence_id})")
        checks.append(CheckRecord(claim.claim_id, "evidence", status, message,
                                  {"evidence_id": ev.evidence_id, "value": ev.value}))
        if not ok:
            violations.append(message)
    if usable:
        return (VerdictStatus.FAIL if violations else VerdictStatus.PASS), checks, violations, []

    reason = "; ".join(rejected) or f"No {claim.parameter} evidence for {claim.mpn}"
    need = NeedEvidence(
        claim.claim_id, claim.parameter, claim.mpn, claim.required_qualifier.value, "GUARANTEED",
        claim.required_conditions.to_dict(), reason,
        f"Supply a production-guaranteed {claim.required_qualifier.value} for {claim.parameter} "
        f"on exact MPN {claim.mpn} covering the requested conditions and units.",
    )
    checks.append(CheckRecord(claim.claim_id, "evidence", VerdictStatus.UNKNOWN, reason))
    return VerdictStatus.UNKNOWN, checks, [], [need]
