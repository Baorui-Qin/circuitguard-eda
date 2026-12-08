"""Prompt-grounded engineering arithmetic, not a board release verdict."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any

from circuitguard.design_modules.catalog import PARTS_CATALOG, PartSpec


@dataclass
class SymbolicPrecheckReport:
    checks: list[dict[str, Any]]
    provenance_ids: list[str]
    entities: dict[str, list[str]]
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_markdown(self) -> str:
        lines = ["### Symbolic engineering precheck"]
        lines.extend(f"- {c['name']} [{c['status']}]: {c['detail']}" for c in self.checks)
        lines.extend(f"- {note}" for note in self.notes)
        lines.append("#### Prompt Entity Coverage Checklist")
        for key, title in (("parts", "Parts"), ("nets", "Nets"),
                           ("local_passives", "Prompt-Specified Board-Local Parts")):
            if self.entities[key]:
                lines.append(f"- {title}: {', '.join(self.entities[key])}")
        if self.provenance_ids:
            lines.append(f"- Sources: {', '.join(self.provenance_ids)}")
        return "\n".join(lines)


_N = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)"
_RANGE = rf"({_N})\s*\.\.\s*({_N})"
_V = r"\s*V\b"
_C = r"\s*°?C\b"
_INPUT = r"\b(?:Vin|VBUS(?:_[\w]+)?|input(?: voltage)?)\s*[:=]?\s*"
_AMBIENT = r"\bambient(?: temperature)?\s*[:=]?\s*"
_NET = (r"GND|VBUS(?:_\w+)?|VCC(?:_\w+)?|VDD(?:_\w+)?|VDDA|VSS|VBAT|NRST|"
        r"SDA|SCL|VREF|CS|SCK|MISO|MOSI|USB_\w+|RS485_\w+|SWDIO|SWCLK|"
        r"UART_\w+|SPI_\w+|I2C\d*_\w+|BOOT0")
_ID = r"[A-Za-z0-9_]+(?:[-./*][A-Za-z0-9_]+)*"
_LOCAL = r"C\d{5,8}"
_PASSIVE = rf"{_N}\s*(?:[kM](?:ohms?|Ω)?|ohms?|Ω|[pnuµ]F)\b"
_AMPS = rf"({_N})\s*(mA|[uµ]A|A)\b"
_CURRENT_SCALE = {"a": Decimal(1), "ma": Decimal(".001"),
                  "ua": Decimal(".000001"), "µa": Decimal(".000001")}


def _numbers(prompt: str, *patterns: str) -> tuple[Decimal, ...]:
    for pattern in patterns:
        match = re.search(pattern, prompt, re.I)
        if match:
            return tuple(Decimal(x) for x in match.groups())
    return ()


def _current(prompt: str, *patterns: str) -> Decimal | None:
    for pattern in patterns:
        m = re.search(pattern, prompt, re.I)
        if m:
            return Decimal(m[1]) * _CURRENT_SCALE[m[2].lower()]
    return None


def _voltage_input(prompt: str) -> tuple[Decimal | None, Decimal | None]:
    low = _numbers(prompt, rf"\bVin_min\s*[:=]?\s*({_N}){_V}")
    high = _numbers(prompt, rf"\bVin_max\s*[:=]?\s*({_N}){_V}")
    # Bind nominal, tolerance, and interval to the same input mention. A later
    # output tolerance or a component's own operating range isn't the board Vin.
    named = re.search(_INPUT + rf"(?=\[?\s*{_N})", prompt, re.I)
    source = prompt[named.end():] if named else prompt
    prefix = r"^" if named else r"(?:^|[,;]\s*|\binput at\s+)"
    span = _numbers(source, prefix + rf"(?:{_N}{_V}\s*(?:nominal\s*)?)?\[?\s*" + _RANGE + _V)
    if not named and not span:
        span = _numbers(source, r"\[\s*" + _RANGE + _V + r"\s*\]",
                        _RANGE + _V + r"\s*(?:input\b|-?to-?)")
    if span:
        return span[0], span[1]
    if low or high:
        return next(iter(low), None), next(iter(high), None)
    tolerance = re.search(prefix + rf"({_N}){_V}\s*(?:nominal\s*)?(?:\+/-|±)\s*({_N})\s*(%|V\b)",
                          source, re.I)
    if tolerance:
        nominal, spread = map(Decimal, tolerance.groups()[:2])
        delta = nominal * spread / 100 if tolerance[3] == "%" else spread
        return nominal - delta, nominal + delta
    nominal = _numbers(source, rf"({_N}){_V}\s*(?:-?to-?|input\b)" if not named else rf"^({_N}){_V}",
                       prefix + rf"({_N}){_V}(?=\s*[,;.]|$)")
    value = next(iter(nominal), None)
    return value, value


def _identifiers(prompt: str, aliases: dict[str, PartSpec]) -> tuple[list[str], list[str]]:
    # Match a whole MPN before looking for generic alphanumeric device names.
    known = [re.escape(s) for s in sorted(aliases, key=len, reverse=True)]
    generic = (r"(?!(?:P[A-K]\d+|(?:pin|RS|SOT|QFN)-\d+)\b)[A-Z]{2,}-?\d[A-Z\d]*(?:-[A-Z\d]+)*"
               r"|[RLCU]_\w+")
    parts, nets = [], []
    part_ids = "|".join([*known, _LOCAL, generic])
    token = rf"(?<![\w-])(?:(?P<net>{_NET})|(?P<part>{part_ids}))(?![\w-])"
    for match in re.finditer(token, prompt, re.I):
        items = nets if match.lastgroup == "net" else parts
        if match[0] not in items:
            items.append(match[0])
    return parts, nets


def _board_passives(prompt: str, aliases: dict[str, PartSpec]) -> dict[str, str]:
    group = rf"{_LOCAL}(?:\s*(?:,\s*(?:and\s+)?|and\s+){_LOCAL})*"
    pairs = {}
    patterns = (rf"\b(?P<ids>{group})\b\s*(?:=|:|are|is|\()?\s*(?P<value>{_PASSIVE})",
                rf"\b(?P<value>{_PASSIVE})\s+(?:resistors?|capacitors?)\s+(?P<ids>{group})\b")
    for pattern in patterns:
        for m in re.finditer(pattern, prompt, re.I):
            for identifier in re.findall(_LOCAL, m["ids"], re.I):
                if identifier.upper() not in aliases:
                    pairs[identifier] = m["value"]
    return pairs


def _record(report: SymbolicPrecheckReport, name: str, status: str, detail: str, **data: Any) -> None:
    report.checks.append({"name": name, "status": status, "detail": detail,
                          **{k: float(v) if isinstance(v, Decimal) else v for k, v in data.items()}})


def _coverage(report: SymbolicPrecheckReport, name: str, part: str, board: tuple,
              rating: tuple, unit: str) -> None:
    lower, upper = board[0] - rating[0], rating[1] - board[1]
    _record(report, name, "COVERED" if min(lower, upper) >= 0 else "VIOLATED",
            f"{part}: board [{board[0]}, {board[1]}] vs rating [{rating[0]}, {rating[1]}] {unit}; "
            f"lower_headroom = {lower:+.2f} {unit}, upper_headroom = {upper:+.2f} {unit}",
            part=part, lower_headroom=lower, upper_headroom=upper)


def _margin(report: SymbolicPrecheckReport, name: str, limit: Decimal, demand: Decimal,
            unit: str, subject: str) -> None:
    margin = limit - demand
    _record(report, name, "SATISFIED" if margin >= 0 else "VIOLATED",
            f"{subject}: {limit.normalize():f} {unit} - {demand.normalize():f} {unit} = "
            f"{margin:+.2f} {unit}", margin=margin)


def compute_symbolic_precheck(user_prompt: str) -> SymbolicPrecheckReport:
    """Compute signed margins when their operands are supplied; never infer missing ratings."""
    p = user_prompt
    aliases = {s.upper(): part for part in PARTS_CATALOG for s in (part.lcsc_part, part.mpn)}
    parts, nets = _identifiers(p, aliases)
    local = _board_passives(p, aliases)
    report = SymbolicPrecheckReport([], ["prompt"], {"parts": parts, "nets": nets,
                                                      "local_passives": list(local)})
    def part_identifier(item: str) -> bool:
        return item.upper() in aliases or bool(
            not re.fullmatch(_NET, item, re.I) and re.search(r"[a-z]", item, re.I)
            and re.search(r"[\d_]", item)
        )

    eco = next((m for m in re.finditer(rf"\bfrom\s+({_ID})\s+to\s+({_ID})", p, re.I)
                if all(part_identifier(item) for item in m.groups())), None)
    if eco:
        old, new = eco.groups()
        report.notes.append(f"legacy_part={old} (reference only; do NOT require replacement limits "
                            "to exceed legacy absolute maximums; compare candidate strictly against "
                            f"the board operating envelope); candidate_replacement={new}")
        parts.extend(s for s in (old, new) if s not in parts)
        candidates = [new]
    else:
        candidates = parts

    # When an explicit board envelope exists, don't substitute a component's
    # datasheet conditions (or an unrelated example) for board requirements.
    envelope = re.search(r"\bboard envelope:\s*", p, re.I)
    board = p[envelope.end():] if envelope else p
    vin_lo, vin_hi = _voltage_input(board)
    vout = _numbers(board, rf"\b(?:Vout(?:_nom)?|VCC_3V3|output)\s*[:=]\s*({_N}){_V}",
                    rf"\bV\s*-?to-?\s*({_N}){_V}", rf"({_N}){_V}\s+output\b")
    if not vout and envelope:
        vout = _numbers(p[:envelope.start()], rf"\bV\s*-?to-?\s*({_N}){_V}")
    load = _current(board, rf"\b(?:Iload(?:_max)?|(?:max\s+)?load)\s*[:=]?\s*{_AMPS}",
                    _AMPS + r"\s*(?:max(?:imum)?\s+)?load\b")
    if load is None:
        # A lone, unlabelled board current is usable; a named component rating is not.
        bare = rf"(?:^|[,;]\s*){_AMPS}\s*(?=[,;.]|$)"
        if len(re.findall(bare, board, re.I)) == 1:
            load = _current(board, bare)
    temp = _numbers(board, _AMBIENT + _RANGE + _C, _RANGE + _C + r"\s+ambient\b")
    if not temp:
        single = _numbers(board, _AMBIENT + rf"({_N}){_C}", rf"({_N}){_C}\s+ambient\b")
        temp = single * 2

    seen = set()
    for identifier in candidates:
        part = aliases.get(identifier.upper())
        if not part or part.category not in {"ldo", "sync_buck"} or part.lcsc_part in seen:
            continue
        seen.add(part.lcsc_part)
        report.provenance_ids.append(f"catalog:{part.lcsc_part}")
        if vin_lo is not None and vin_hi is not None:
            _coverage(report, "input_voltage_interval", part.mpn, (vin_lo, vin_hi),
                      (Decimal(str(part.vin_min_v)), Decimal(str(part.vin_max_v))), "V")
        if load is not None:
            _margin(report, "load_current", Decimal(str(part.iout_max_a)), load, "A", part.mpn)
        if vin_lo is not None and vout:
            _margin(report, "dropout", vin_lo - vout[0], Decimal(str(part.dropout_v)), "V",
                    f"{part.mpn} (lower dropout_v is better)")
        if temp:
            _coverage(report, "temperature_envelope", part.mpn, temp,
                      (Decimal(str(part.temp_min_c)), Decimal(str(part.temp_max_c))), "C")

    rating = _numbers(p, r"\b(?:rated|temperature rating|guaranteed)\s*[:=]?\s*" + _RANGE + _C)
    if temp and rating:
        _coverage(report, "temperature_envelope", "prompt-stated part", temp, rating, "C")
    theta = _numbers(p, rf"\btheta_ja\s*[:=]?\s*({_N}){_C}\s*/\s*W\b")
    tj_max = _numbers(p, rf"\bTj_max\s*[:=]?\s*({_N}){_C}")
    if theta and tj_max and vin_hi is not None and vout and load is not None and temp:
        ignd = _current(p, rf"\bIgnd_max\s*[:=]?\s*{_AMPS}")
        pd = (vin_hi - vout[0]) * load + vin_hi * (ignd or 0)
        tj = temp[1] + pd * theta[0]
        margin = tj_max[0] - tj
        _record(report, "linear_thermal_budget", "SATISFIED" if margin >= 0 else "VIOLATED",
                f"Pd_worst_w = {pd.normalize():f} W; Tj = {tj:.2f} C "
                f"{'<=' if margin >= 0 else '>'} {tj_max[0]} C; thermal_margin_c = {margin:+.2f} C"
                + (" (Ignd term omitted: no value supplied)" if ignd is None else ""),
                Pd_worst_w=pd, Tj_est_c=tj, thermal_margin_c=margin)

    clamp = _numbers(p, rf"\bVclamp(?:_max)?\s*[:=]?\s*({_N}){_V}")
    vmax = _numbers(p, rf"\bVmax\s*[:=]?\s*({_N}){_V}")
    if clamp and vmax:
        _margin(report, "pin_clamp", vmax[0], clamp[0], "V", "pin Vmax - Vclamp")
    isat = _current(p, rf"\bIsat\s*[:=]?\s*{_AMPS}")
    ipeak = _current(p, rf"\bIpeak\s*[:=]?\s*{_AMPS}")
    if isat is not None and ipeak is not None:
        _margin(report, "inductor_saturation", isat, ipeak, "A", "Isat - Ipeak")

    _scan_evidence(p, report)
    _wiring_notes(p, nets, report)
    report.notes.extend(f"{identifier}: {value} (prompt-specified)" for identifier, value in local.items())
    return report


def _scan_evidence(p: str, report: SymbolicPrecheckReport) -> None:
    def near(a: str, b: str) -> bool:
        return bool(re.search(rf"(?:{a})[^.;!?]{{0,64}}(?:{b})|(?:{b})[^.;!?]{{0,64}}(?:{a})", p, re.I))

    for name, present, detail in (
        ("typical_only_claim_present", re.search(r"\btypical[_ -]only\b", p, re.I),
         "Typical values are not guaranteed limits."),
        ("missing_temp_or_thermal_claim", near(r"\bmissing\b",
         r"\b(?:temperature|thermal|min(?:imum)?|max(?:imum)?|theta_ja|Isat|characterization)\b"),
         "Prompt mentions missing characterization or limits."),
        ("pin1_mirror_conflict_present", near(r"\bmirrored\b", r"\b(?:pin[- ]?1|footprint)\b"),
         "Check symbol and footprint orientation against the package drawing."),
    ):
        if present:
            _record(report, name, "PRESENT", detail)


def _wiring_notes(p: str, nets: list[str], report: SymbolicPrecheckReport) -> None:
    mentioned = {net.upper() for net in nets}
    for value, signals, note in (
        (r"5\.1\s*k", {"USB_CC1", "USB_CC2"}, "Role Invariant [USB-C Rd]: 5.1k pull-down resistors "
         "connect independently from USB_CC1 -> GND and USB_CC2 -> GND (never wire 5.1k across "
         "I2C SDA/SCL; never share one resistor between CC1 and CC2)"),
        (r"4\.7\s*k", {"SDA", "SCL"}, "Role Invariant [I2C Pull-Up]: 4.7k resistors connect "
         "from SDA -> VCC_3V3 and SCL -> VCC_3V3"),
        (r"100\s*nF", {"VCC_3V3", "VDD", "VBUS_5V", "GND", "VREF"}, "Role Invariant [Decoupling]: "
         "100nF bypass capacitors connect across the rail and GND near IC supply pins"),
    ):
        if signals & mentioned and re.search(rf"(?<![\w.]){value}\b", p, re.I):
            report.notes.append(note)
