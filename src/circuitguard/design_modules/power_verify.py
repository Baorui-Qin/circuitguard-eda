"""Analytical and optional ngspice transient verification of the 3.3 V rail."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .synthesizer import SynthesizedDesign


@dataclass
class PowerRailReport:
    rail_name: str
    backend: str
    vout_nominal_v: float
    vout_min_v: float
    vout_max_v: float
    ripple_mv: float
    dropout_margin_v: float
    power_dissipation_w: float
    junction_temp_est_c: float
    pass_criteria: dict[str, object] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    spice_netlist: str = ""


def build_power_spice_netlist(design: SynthesizedDesign) -> str:
    """Build a behavioral power-stage model, not a foundry-accurate IC model."""
    envelope = design.circuit_ir["operating_envelope"]
    assert isinstance(envelope, dict)
    req = design.request
    part = next(p for p in design.circuit_ir["components"] if p["refdes"] == "U2_REG")  # type: ignore[index]
    # Recover the catalog ratings through the evidence-independent IR fields.
    from .catalog import PARTS_BY_LCSC
    spec = PARTS_BY_LCSC[str(part["lcsc_part"])]
    if spec.category == "ldo":
        output = (
            "Ereg VREG 0 VALUE={min(V(VIN_PROTECTED)-I(Vsense)*%g, %g)}\n"
            "Rsense VREG VCC_3V3 0.001"
        ) % (spec.dropout_v, req.vout_v)
        notes = f"* Behavioral LDO {spec.mpn}, series resistance {spec.dropout_v:g} ohm."
    else:
        duty = req.vout_v / req.vin_v
        frequency = 500_000.0
        period = 1e6 / frequency
        output = (
            f"Vsw SW_NODE 0 PULSE(0 {req.vin_v:g} 0 10n 10n {period * duty:.12g} {period:.12g})\n"
            "L1 SW_NODE VCC_3V3 4.7u IC=0.2"
        )
        notes = f"* Averaged-inductor buck model, fixed {frequency / 1000:g} kHz, duty {duty:.4f}."
    return f"""{notes}
* Deterministic smoke/regression netlist; replace with vendor model for signoff.
VIN VBUS_5V 0 DC {req.vin_v:g} AC 1
Rsource VBUS_5V VIN_PROTECTED 0.05
Cbulk VIN_PROTECTED 0 10u IC={req.vin_v:g}
{output}
Cout VCC_3V3 0 10u IC={req.vout_v:g} ESR=0.02
Cdec VCC_3V3 0 100n
Vload VCC_3V3 0 DC {req.max_load_a:g}
Istep 0 VCC_3V3 PULSE(0 {req.max_load_a:g} 2m 1u 1u 500u 5m)
.tran 10u 5m 0 10u UIC
.control
run
set filetype=ascii
wrdata __circuitguard_transient.txt v(VCC_3V3) v(VIN_PROTECTED) i(Vsource)
quit
.endc
.end
"""


def _parse_transient(path: Path) -> list[float]:
    values: list[float] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        fields = line.split()
        if len(fields) >= 2:
            try:
                values.append(float(fields[1]))
            except ValueError:
                continue
    if not values:
        raise ValueError("ngspice produced no transient voltage samples")
    return values


def verify_power_rail(
    design: SynthesizedDesign, *, use_ngspice_if_available: bool = True,
    ambient_temp_c: float | None = None,
) -> PowerRailReport:
    req = design.request
    component = next(c for c in design.circuit_ir["components"] if c["refdes"] == "U2_REG")
    from .catalog import PARTS_BY_LCSC
    spec = PARTS_BY_LCSC[str(component["lcsc_part"])]
    ambient = req.ambient_temp_c if ambient_temp_c is None else ambient_temp_c
    current = req.max_load_a
    vin, vout = req.vin_v, req.vout_v
    netlist = build_power_spice_netlist(design)
    notes: list[str] = []
    samples: list[float] = []
    backend = "analytical"
    ngspice = shutil.which("ngspice") if use_ngspice_if_available else None
    if ngspice:
        try:
            with tempfile.TemporaryDirectory(prefix="circuitguard_power_") as directory:
                folder = Path(directory)
                cir = folder / "power.cir"
                cir.write_text(netlist, encoding="utf-8")
                # Keep all generated files inside the private temporary folder.
                script = netlist.replace("__circuitguard_transient.txt", str((folder / "transient.txt").as_posix()))
                cir.write_text(script, encoding="utf-8")
                completed = subprocess.run(
                    [ngspice, "-b", "-o", str(folder / "ngspice.log"), str(cir)],
                    cwd=folder, capture_output=True, text=True, timeout=60, check=False,
                )
                data = folder / "transient.txt"
                if completed.returncode != 0 or not data.exists():
                    log = folder / "ngspice.log"
                    detail = log.read_text(encoding="utf-8", errors="replace")[-800:] if log.exists() else completed.stderr[-800:]
                    raise RuntimeError(f"ngspice exited {completed.returncode}: {detail}")
                samples = _parse_transient(data)
                backend = "ngspice"
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            notes.append(f"ngspice fallback to analytical model: {exc}")

    dropout_margin = vin - spec.dropout_v - vout
    if backend == "ngspice":
        # Skip the first millisecond so initial capacitor charge does not
        # masquerade as steady-state ripple.
        settled = samples[len(samples) // 5:]
        vmin, vmax = min(settled), max(settled)
        ripple = (vmax - vmin) * 500.0  # peak-to-peak/2, in mV
        nominal = (vmax + vmin) / 2.0
    else:
        if spec.category == "ldo":
            # Equivalent 22 uF output capacitance; conservative ESR/transient
            # estimate rather than a small-signal stability prediction.
            ripple_v = current * 0.02 + current * 2e-6 / 22e-6
            min_regulated = min(vout, vin - spec.dropout_v)
            vmin = min_regulated - ripple_v / 2.0
            vmax = vout + ripple_v / 2.0
            ripple = ripple_v * 500.0
            nominal = vout
        else:
            frequency = 500_000.0
            duty = vout / vin
            delta_i = (vin - vout) * duty / (4.7e-6 * frequency)
            ripple_v = delta_i / (8.0 * frequency * 10e-6) + delta_i * 0.02
            vmin, vmax = vout - ripple_v / 2.0, vout + ripple_v / 2.0
            ripple = ripple_v * 500.0
            nominal = vout
        notes.append("Analytical estimate uses catalog ratings; it does not prove loop stability or transient response.")

    if spec.category == "ldo":
        dissipation = max(0.0, vin - vout) * current
    else:
        efficiency = 0.90
        dissipation = max(0.0, vout * current * (1.0 / efficiency - 1.0))
    theta_ja = {"SOT-23-5": 90.0, "SOT-23-3": 90.0, "SOT-223": 60.0, "SOIC-8": 90.0}.get(spec.package, 90.0)
    junction = ambient + dissipation * theta_ja
    criteria: dict[str, object] = {
        "vout_min_v": {"actual": round(vmin, 6), "limit_min": 3.0, "passed": vmin >= 3.0},
        "vout_max_v": {"actual": round(vmax, 6), "limit_max": 3.6, "passed": vmax <= 3.6},
        "ripple_mv": {"actual": round(ripple, 6), "limit_max": 50.0, "passed": ripple <= 50.0},
        "dropout_margin_v": {"actual": round(dropout_margin, 6), "limit_min": 0.05, "passed": dropout_margin >= 0.05},
        "junction_temp_est_c": {"actual": round(junction, 6), "limit_max": 115.0, "passed": junction <= 115.0},
        "ambient_temp_c": ambient,
    }
    passed = all(bool(c["passed"]) for c in criteria.values() if isinstance(c, dict))
    criteria["passed"] = passed
    if ambient < spec.temp_min_c or ambient > spec.temp_max_c:
        criteria["passed"] = False
        notes.append("Ambient temperature is outside the selected regulator's catalog rating.")
    return PowerRailReport(
        rail_name="VCC_3V3", backend=backend,
        vout_nominal_v=round(nominal, 6), vout_min_v=round(vmin, 6),
        vout_max_v=round(vmax, 6), ripple_mv=round(ripple, 6),
        dropout_margin_v=round(dropout_margin, 6),
        power_dissipation_w=round(dissipation, 6), junction_temp_est_c=round(junction, 6),
        pass_criteria=criteria, notes=notes, spice_netlist=netlist,
    )
