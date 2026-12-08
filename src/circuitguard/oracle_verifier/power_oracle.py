"""Conservative rail checks. A rail specification is a requirement, not a model."""

from dataclasses import asdict, dataclass
import math
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from circuitguard.contracts import (
    CheckRecord, EvidenceBundle, OperatingConditions, Qualifier, VerdictStatus,
)
from circuitguard.ir import CircuitIR, ComponentIR, NeedEvidence, PowerRailSpec

from .evidence_gate import ClaimSpec, EvidenceResult, admitted, evaluate_claim
from .geometry import is_ground
from .topology import Pad, connections, named_pads


@dataclass
class PowerOracleResult:
    rail_name: str
    backend: str = "analytical"
    ripple_mv: float | None = None
    overshoot_mv: float | None = None
    dropout_margin_v: float | None = None
    load_margin_a: float | None = None
    junction_temp_est_c: float | None = None
    vout_min_v: float | None = None
    vout_max_v: float | None = None


def _regulates(c: ComponentIR, pads: dict[Pad, str], rail: str, ir: CircuitIR) -> bool:
    names = named_pads(c)
    if "GND" not in names or not {"IN", "VIN"} & names.keys():
        return False
    if any(pads.get((c.refdes, names[p])) == rail for p in ("VOUT", "OUT") if p in names):
        return True
    sw = pads.get((c.refdes, names.get("SW", "")))
    return sw is not None and any(
        {n for (r, _), n in pads.items() if r == ref} == {sw, rail} and sw != rail
        for ref in ir.components if ref.upper().startswith("L")
    )


def _spice_step(executable: str, load: float, delay: float, cap: float, esr: float) -> float:
    # Integrate the full load-release current into C until the controller responds.
    # Only validated numeric values enter the deck; no vendor code or net names.
    with tempfile.TemporaryDirectory(prefix="cg-rail-") as tmp:
        deck = Path(tmp, "step.cir")
        deck.write_text(f"load release bound\nI1 0 out {load}\nR1 out cap {max(esr, 1e-12)}\n"
                        f"C1 cap 0 {cap} IC=0\n.tran {delay/100} {delay} uic\n"
                        ".meas tran peak MAX v(out)\n.end\n", encoding="ascii")
        run = subprocess.run([executable, "-n", "-b", deck.name], cwd=tmp, capture_output=True,
                             text=True, timeout=10, check=True)
        found = re.search(r"^\s*peak\s*=\s*([+\-\d.eE]+)", run.stdout, re.M)
        if not found or not math.isfinite(peak := float(found[1])):
            raise ValueError("no finite ngspice peak")
        return peak * 1000


def _verify_rail(ir: CircuitIR, rail: PowerRailSpec, bundles: dict[str, EvidenceBundle],
                 spice: str | None) -> EvidenceResult:
    pads, errors = connections(ir)
    regs = [c for c in ir.components.values() if _regulates(c, pads, rail.rail_name, ir)]
    result = PowerOracleResult(rail.rail_name)
    record_id = f"power:{rail.rail_name}"
    checks: list[CheckRecord] = []
    needs: list[NeedEvidence] = []
    cond = OperatingConditions(temp_c=(rail.temp_min_c, rail.temp_max_c),
                               vin_v=(rail.vin_min_v, rail.vin_max_v),
                               iout_a=rail.iout_max_a, freq_hz=rail.freq_hz)
    headroom = rail.vin_min_v - rail.vout_nom_v
    if headroom < 0:
        errors.append(f"{rail.rail_name}: negative dropout headroom ({headroom:g} V)")
    if len(regs) != 1:
        needs.append(NeedEvidence(record_id, "regulator", rail.rail_name, "MAX", "GUARANTEED",
                                  cond.to_dict(), "Cannot identify one regulator driving this rail",
                                  "Identify the regulator output or switch/inductor path in the IR."))
    else:
        reg = regs[0]
        evs = bundles[reg.mpn].parameters if reg.mpn in bundles else []

        def bound(parameter: str, unit: str, q: Qualifier, limit: float | None = None, *,
                  source: ComponentIR = reg, conditions: OperatingConditions = cond) -> float | None:
            items = bundles[source.mpn].parameters if source.mpn in bundles else []
            claim = ClaimSpec(f"{record_id}:{source.refdes}:{parameter}:{q.value}", source.mpn,
                              parameter, q, limit if limit is not None else 0, "<=" if q is Qualifier.MAX else ">=",
                              conditions, unit, source.refdes)
            if limit is None:
                usable, _ = admitted(claim, items)
                if usable:
                    worst = (max if q is Qualifier.MAX else min)(ev.value for ev in usable)
                    invalid = any(ev.value < 0 for ev in usable)
                    if invalid:
                        errors.append(f"{source.refdes}: negative physical model input {parameter}")
                    checks.append(CheckRecord(claim.claim_id, "power_model",
                                  VerdictStatus.FAIL if invalid else VerdictStatus.PASS,
                                  "Admitted guaranteed model input", {"value": worst, "unit": unit,
                                  "evidence_ids": [e.evidence_id for e in usable]}))
                    return worst
            _, records, violations, missing = evaluate_claim(claim, items)
            checks.extend(records)
            errors.extend(violations)
            needs.extend(missing)
            values = [float(r.details["value"]) for r in records if "value" in r.details]
            return (max(values) if q is Qualifier.MAX else min(values)) if values else None

        hi, lo = Qualifier.MAX, Qualifier.MIN
        dropout = bound("dropout_mv", "mV", hi, headroom * 1000)
        current = bound("iout_max_a", "A", lo, rail.iout_max_a)
        if dropout is not None:
            result.dropout_margin_v = headroom - dropout / 1000
            if dropout < 0:
                errors.append(f"{reg.refdes}: dropout bound cannot be negative")
        if current is not None:
            result.load_margin_a = current - rail.iout_max_a
        tol = rail.vout_nom_v * rail.vout_tol_pct / 100
        params = {ev.parameter for ev in evs}
        result.vout_min_v = bound("vout_min_v" if "vout_min_v" in params else "vout_v",
                                  "V", lo, rail.vout_nom_v - tol)
        result.vout_max_v = bound("vout_max_v" if "vout_max_v" in params else "vout_v",
                                  "V", hi, rail.vout_nom_v + tol)
        if (result.vout_min_v is not None and result.vout_max_v is not None and
                result.vout_min_v > result.vout_max_v):
            errors.append(f"{reg.refdes}: contradictory minimum and maximum output voltage")
        # No package thermal limit is specified by PowerRailSpec. Report the
        # worst-case temperature; do not invent a junction-temperature rating.
        if "temp_rise_c" not in params and "theta_ja_c_per_w" in params and "SW" not in named_pads(reg):
            theta = bound("theta_ja_c_per_w", "C/W", hi)
            rise = (theta * (rail.vin_max_v - result.vout_min_v) * rail.iout_max_a
                    if theta is not None and result.vout_min_v is not None else None)
        else:
            rise = bound("temp_rise_c", "C", hi)
        if rise is not None:
            result.junction_temp_est_c = rail.temp_max_c + rise
        caps = [c for c in ir.components.values() if c.refdes.upper().startswith("C") and
                rail.rail_name in (ends := [n for (r, _), n in pads.items() if r == c.refdes])
                and len(ends) == 2 and any(is_ground(n) for n in ends)]
        use_step = ("overshoot_mv" not in params and len(caps) == 1 and "response_time_us" in params)
        use_ripple = ("ripple_mv" not in params and len(caps) == 1 and rail.freq_hz is not None
                      and "inductor_ripple_a" in params)
        cap = esr = None
        if use_step or use_ripple:
            cap_cond = OperatingConditions(temp_c=cond.temp_c, dc_bias_v=rail.vout_nom_v + tol,
                                           freq_hz=rail.freq_hz)
            cap = bound("eff_capacitance_uf", "uF", lo, 0, source=caps[0], conditions=cap_cond)
            esr = bound("esr_ohm", "ohm", hi, source=caps[0], conditions=cap_cond)
            if (cap is not None and cap <= 0) or (esr is not None and esr < 0):
                errors.append(f"{rail.rail_name}: invalid capacitance/ESR model")
        switching_step = use_step and "SW" in named_pads(reg)
        delta_i = bound("inductor_ripple_a", "A", hi) if use_ripple or switching_step else None
        if use_ripple:
            if delta_i is not None and cap and cap > 0 and esr is not None and rail.freq_hz:
                result.ripple_mv = 1000 * delta_i * (esr + 1e6 / (8 * rail.freq_hz * cap))
        else:
            result.ripple_mv = bound("ripple_mv", "mV", hi, rail.ripple_max_mv)
        if use_step:
            delay = bound("response_time_us", "us", hi)
            peak_load = rail.iout_max_a + (delta_i or 0) / 2 if switching_step else rail.iout_max_a
            if (delay is not None and cap and cap > 0 and esr is not None and
                    (not switching_step or delta_i is not None)):
                result.overshoot_mv = 1000 * peak_load * (esr + delay / cap)
                if spice and delay > 0:
                    try:
                        peak = _spice_step(spice, peak_load, delay * 1e-6, cap * 1e-6, esr)
                    except (ValueError, OSError, subprocess.SubprocessError):
                        pass  # The analytical envelope remains binding.
                    else:
                        result.backend = "analytical+ngspice"
                        result.overshoot_mv = max(result.overshoot_mv, peak)
        else:
            result.overshoot_mv = bound("overshoot_mv", "mV", hi, rail.transient_overshoot_max_mv)
        for name, value, limit in (("ripple", result.ripple_mv, rail.ripple_max_mv),
                                   ("overshoot", result.overshoot_mv, rail.transient_overshoot_max_mv)):
            if value is not None and not 0 <= value <= limit:
                errors.append(f"{rail.rail_name}: {name} {value:g} mV outside [0, {limit:g}]")
    details = asdict(result)
    for name, value in details.items():
        if isinstance(value, float) and not math.isfinite(value):
            errors.append(f"{rail.rail_name}: {name} outside finite model range")
            details[name] = None
    status = VerdictStatus.FAIL if errors else VerdictStatus.UNKNOWN if needs else VerdictStatus.PASS
    checks.append(CheckRecord(record_id, "power", status, "Worst-case power rail bounds", details))
    return status, checks, errors, needs


def verify_power_rails(ir: CircuitIR, evidence_bundles: dict[str, EvidenceBundle], *,
                       use_ngspice: bool = True) -> EvidenceResult:
    checks: list[CheckRecord] = []
    errors: list[str] = []
    needs: list[NeedEvidence] = []
    spice = shutil.which("ngspice") if use_ngspice else None
    for rail in ir.power_rails:
        _, records, violations, missing = _verify_rail(ir, rail, evidence_bundles, spice)
        checks.extend(records)
        errors.extend(violations)
        needs.extend(missing)
    return VerdictStatus.FAIL if errors else VerdictStatus.UNKNOWN if needs else VerdictStatus.PASS, checks, errors, needs
