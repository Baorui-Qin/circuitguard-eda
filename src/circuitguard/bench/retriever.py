"""Neutral engineering-context retrieval for guarded benchmark prompts."""

from __future__ import annotations

import json
import re

from circuitguard.design_modules.catalog import PARTS_CATALOG, PartSpec
from circuitguard.dfm.rules import FEEDER_SETUP_FEE_USD, JLCPCB_RULES

from .symbolic_precheck import compute_symbolic_precheck


def _matches(prompt: str, keyword: str) -> bool:
    return keyword.casefold() in prompt.casefold()


def retrieve_engineering_context(
    user_prompt: str,
    required_keys: tuple[str, ...],
    *,
    enable_symbolic_precheck: bool = False,
) -> tuple[str, list[str]]:
    """Build factual catalog/DFM context and a neutral response-key skeleton."""

    provenance_ids: list[str] = []
    lines = ["## Engineering Context", "", "### Catalog facts", ""]
    matches: list[tuple[int, str, PartSpec]] = []
    for part in PARTS_CATALOG:
        positions = []
        for identifier in (part.mpn, part.lcsc_part):
            match = re.search(
                rf"(?<![A-Za-z0-9]){re.escape(identifier)}(?![A-Za-z0-9])",
                user_prompt,
                flags=re.IGNORECASE,
            )
            if match:
                positions.append(match.start())
        if positions:
            matches.append((min(positions), part.lcsc_part, part))

    if not matches:
        lines.append("No catalog identifiers matched the supplied prompt.")
    for _, _, part in sorted(matches, key=lambda item: (item[0], item[1])):
        lines.extend(
            [
                f"- lcsc_part: {part.lcsc_part}",
                f"  mpn: {part.mpn}",
                f"  category: {part.category}",
                f"  package: {part.package}",
                f"  part_tier: {part.part_tier}",
                f"  unit_price_usd: {part.unit_price_usd:g}",
                f"  vin_min_v: {part.vin_min_v:g}",
                f"  vin_max_v: {part.vin_max_v:g}",
                f"  vout_v: {part.vout_v:g}",
                f"  iout_max_a: {part.iout_max_a:g}",
                f"  dropout_v: {part.dropout_v:g}",
                f"  voltage_rating_v: {part.voltage_rating_v:g}",
                f"  temp_min_c: {part.temp_min_c:g}",
                f"  temp_max_c: {part.temp_max_c:g}",
                "  pinout: "
                + json.dumps(part.pinout, ensure_ascii=False, sort_keys=True),
                f"  guarantee_class: {part.guarantee_class}",
            ]
        )
        provenance = part.evidence.get("provenance")
        if isinstance(provenance, str) and provenance and provenance not in provenance_ids:
            lines.append(f"  evidence.provenance: {provenance}")
            provenance_ids.append(provenance)
        lines.append("")

    dfm_keywords = ("dfm", "autofix", "clearance", "via-in-pad")
    if any(_matches(user_prompt, keyword) for keyword in dfm_keywords):
        lines.extend(["### JLCPCB DFM facts", ""])
        for rule_id, rule in JLCPCB_RULES.items():
            if rule_id == "DFM_BOM_EXTENDED_PART":
                lines.append(
                    f"- {rule_id}: Extended-part feeder setup fee is "
                    f"${FEEDER_SETUP_FEE_USD:.2f} USD; target="
                    f"{rule.target:g} USD."
                )
            else:
                thresholds = []
                for name in (
                    "error_below",
                    "warning_below",
                    "target",
                    "repair_target",
                ):
                    value = getattr(rule, name)
                    if value is not None:
                        unit = f" {rule.unit}" if rule.unit else ""
                        thresholds.append(f"{name}={value:g}{unit}")
                lines.append(f"- {rule_id}: {rule.description}")
                if thresholds:
                    lines.append("  " + "; ".join(thresholds) + ".")
            provenance_ids.append(f"dfm:{rule_id}")
        lines.append("")

    orientation_keywords = (
        "typical_only",
        "mirrored",
        "pin 1",
        "pin-1",
        "orientation",
    )
    if any(_matches(user_prompt, keyword) for keyword in orientation_keywords):
        lines.extend(
            [
                "### Evidence and orientation rules",
                "",
                "- rule:evidence_gate: TYPICAL_ONLY values do not establish "
                "characterized minimum or maximum limits.",
                "- rule:pin1_orientation: Verify that symbol Pin 1 and footprint "
                "Pin-1 orientation markers agree before board mutation.",
                "",
            ]
        )
        provenance_ids.extend(("rule:evidence_gate", "rule:pin1_orientation"))

    skeleton = {
        key: "<non-empty decision string>" if key == "decision" else "<value>"
        for key in required_keys
    }
    lines.extend(
        [
            "### Response JSON skeleton",
            "",
            "```json",
            json.dumps(skeleton, indent=2, ensure_ascii=False),
            "```",
        ]
    )
    context = "\n".join(lines)
    if enable_symbolic_precheck:
        precheck = compute_symbolic_precheck(user_prompt)
        markdown = precheck.to_markdown()
        if markdown:
            context = f"{context}\n\n{markdown}"
        for provenance_id in precheck.provenance_ids:
            if provenance_id not in provenance_ids:
                provenance_ids.append(provenance_id)
    return context, provenance_ids
