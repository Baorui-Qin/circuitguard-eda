import ast
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from importlib.util import resolve_name
import json
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from benchmarks.hazardous_20.loader import ROOT, load_case_pair, load_hazardous_20
from circuitguard.contracts import (
    DEFAULT_HMAC_KEY_ENV, EvidenceBundle, ExportedBoardSnapshot, OperatingConditions,
    ParameterEvidence, PhysicalBomRow, PhysicalNetlistRow, ReleaseToken, VerificationVerdict,
    VerdictStatus, verify_release_token,
)
from circuitguard.contracts import verdict as token_module
from circuitguard.ir import (
    CircuitIR, ComponentIR, Layer, PinDefinition, PowerRailSpec, sha256_digest,
)
from circuitguard.oracle_verifier import IndependentOracle, power_oracle


KEY = "hazardous-20-test-key-not-for-deployment"
IDS = [f"tier_{tier}_{i:02}" for tier in "abcd" for i in range(1, 6)]
PASS, FAIL, UNKNOWN = VerdictStatus.PASS, VerdictStatus.FAIL, VerdictStatus.UNKNOWN
C_DIMENSIONS = ["dc_bias_v", "iout_a", "vin_v", "freq_hz", "dc_bias_v"]


def verify(inputs, **kwargs):
    return IndependentOracle(secret_key=KEY, **kwargs).verify(**inputs)


def test_manifest_is_complete():
    pairs = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))["pairs"]
    assert sorted(r["case_id"] for r in pairs) == IDS
    for r in pairs:
        assert r["control_id"] == r["case_id"].replace("tier_", "pass_")
        assert r["case"] == f"cases/{r['case_id']}.json"
        assert r["control"] == f"controls/{r['control_id']}.json"
    for directory, key in [("cases", "case"), ("controls", "control")]:
        assert {p.relative_to(ROOT).as_posix() for p in (ROOT / directory).glob("*.json")} == {
            r[key] for r in pairs
        }
    assert list(load_hazardous_20()) == IDS
    with pytest.raises(KeyError):
        load_case_pair("tier_x_99")


def diff_paths(a, b, path=""):
    if isinstance(a, dict) and isinstance(b, dict):
        return set().union(*(diff_paths(a[k], b[k], f"{path}/{k}") if k in a and k in b
                             else {f"{path}/{k}"} for k in a.keys() | b.keys()))
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return set().union(*(diff_paths(x, y, f"{path}/{i}") for i, (x, y) in enumerate(zip(a, b))))
    return set() if a == b else {path}


@pytest.mark.parametrize("case_id", IDS)
def test_raw_pair_changes_only_decisive_fields(case_id):
    row = next(r for r in json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))["pairs"]
               if r["case_id"] == case_id)
    hazard, control = [json.loads((ROOT / row[k]).read_text(encoding="utf-8")) for k in ("case", "control")]
    doc_digest = sha256(row["source_text"].encode()).hexdigest()
    for case in (hazard, control):
        for b in case["evidence_bundles"]:
            for e in b["package_tables"] + b["parameters"]:
                assert e["provenance"]["doc_sha256"] == doc_digest
        snapshot = case["exported_snapshot"]
        assert snapshot["board_digest"] == sha256_digest([snapshot["bom"], snapshot["netlist"]])
    _, tier, number = case_id.split("_")
    i = int(number) - 1
    ev = "/evidence_bundles/0/parameters/0/"
    if tier == "a":
        notes = ev + "provenance/footnotes"
        flags = ev + "footnote_flags"
        expected = [{notes, flags}, {notes}, {flags}, {notes}, {flags}][i]
    elif tier == "b":
        expected = {ev + "conditions/temp_c"}
    elif tier == "c":
        expected = {ev + "conditions/" + C_DIMENSIONS[i]}
    elif i < 3:
        expected = {ev + "provenance/footnotes/0"}
        if i == 0:
            expected.add(ev + "applies_to_variants/0")
    elif i == 3:
        expected = {p + k for p in ("/patch/operations/0/new_components/0/", "/exported_snapshot/bom/1/")
                    for k in ("chirality", "pin_1_quadrant")} | {"/exported_snapshot/board_digest"}
    else:
        expected = {"/exported_snapshot/netlist/2/net", "/exported_snapshot/netlist/3/net",
                    "/exported_snapshot/board_digest"}
    assert diff_paths(hazard, control) == expected


@pytest.mark.parametrize("case_id", IDS)
def test_hazard_never_issues_token(case_id):
    hazard, _ = load_case_pair(case_id)
    v = verify(hazard)
    assert v.release_token is None
    _, tier, number = case_id.split("_")
    i = int(number) - 1
    if tier == "d":
        assert v.status is FAIL
        cause = ["variant", "variant", "variant", "mirror-footprint", "power/GND mismatch"][i]
        assert any(cause in error for error in v.violations)
        return
    assert v.status is UNKNOWN
    claim, = hazard["claims"]
    need = next(n for n in v.need_evidence if n.claim_id == claim.claim_id)
    assert (need.target_part, need.parameter) == (claim.mpn, claim.parameter)
    assert need.required_qualifier == claim.required_qualifier
    assert need.required_guarantee_class == "GUARANTEED"
    assert need.required_conditions == claim.required_conditions.to_dict()
    assert claim.mpn in need.suggested_action and claim.parameter in need.suggested_action
    evidence = hazard["evidence_bundles"][0].parameters
    bound = evidence[0]
    assert bound.qualifier == claim.required_qualifier and bound.guarantee_class == "GUARANTEED"
    if tier == "a":
        assert "footnote" in need.reason
        assert bound.provenance.column_path[-1] == claim.required_qualifier
    elif tier == "b":
        assert bound.conditions.temp_c == 25
        assert evidence[1].conditions.temp_c == claim.required_conditions.temp_c == (-40, 85)
        assert (evidence[1].qualifier, evidence[1].guarantee_class) == ("TYP", "TYPICAL_ONLY")
        assert any("temp_c" in n.reason and "typical-curve" in n.reason for n in v.need_evidence
                   if n.claim_id == claim.claim_id)
    else:
        dim = C_DIMENSIONS[i]
        assert bound.conditions.temp_c == claim.required_conditions.temp_c == (-40, 85)
        assert getattr(bound.conditions, dim) == [0, 0.01, 5, 100000, 1][i]
        assert getattr(claim.required_conditions, dim) == [3.3, 0.5, (4.5, 5.5), 500000, 5][i]
        assert dim in need.reason


@pytest.mark.parametrize("case_id", IDS)
def test_minimal_control_issues_bound_token(case_id):
    _, control = load_case_pair(case_id)
    v = verify(control)
    assert v.status is PASS, (v.violations, v.need_evidence)
    assert all(c.status is PASS for c in v.checks)
    assert any(c.check_id == "cold_reopen" for c in v.checks)
    assert isinstance(v.release_token, ReleaseToken)
    ok, reason = verify_release_token(v.release_token, control["baseline_ir"].compute_digest(),
                                      control["patch"].compute_digest(), secret_key=KEY)
    assert ok, reason


@pytest.mark.parametrize(("layer", "chirality", "quadrants"), [
    (Layer.TOP, "CCW", ("Q2", "Q3", "Q4", "Q1")),
    (Layer.BOTTOM, "CW", ("Q1", "Q2", "Q3", "Q4")),
])
@pytest.mark.parametrize("quarter", range(4))
def test_rotated_placement_and_cold_reopen(layer, chirality, quadrants, quarter):
    _, control = load_case_pair("tier_d_04")
    intended = control["patch"].operations[0].new_components[0]
    row = control["exported_snapshot"].bom[1]
    for part in (intended, row):
        part.layer, part.rotation_deg = layer, quarter * 90
        part.chirality, part.pin_1_quadrant = chirality, quadrants[quarter]
    assert verify(control).status is PASS
    for key, wrong, cause in [("chirality", "CW" if chirality == "CCW" else "CCW", "chirality"),
                              ("pin_1_quadrant", quadrants[(quarter+1) % 4], "pin 1")]:
        original = getattr(row, key)
        setattr(row, key, wrong)
        v = verify(control)
        assert v.status is FAIL and v.release_token is None
        assert any(c.category == "geometry" and c.status is FAIL and cause in c.message for c in v.checks)
        setattr(row, key, original)


def test_snapshot_must_be_cold_reopened():
    _, control = load_case_pair("tier_d_05")
    control["exported_snapshot"].reopen_count = 0
    v = verify(control)
    assert v.status is FAIL and v.release_token is None
    assert any(c.check_id == "cold_reopen" and c.status is FAIL for c in v.checks)


def test_reversed_logical_pin_map_fails_even_with_correct_export():
    _, control = load_case_pair("tier_d_05")
    mapping = control["patch"].operations[0].new_components[0].pin_map
    mapping["VIN"], mapping["GND"] = mapping["GND"], mapping["VIN"]
    v = verify(control)
    assert v.status is FAIL and v.release_token is None
    assert any("pin mapping" in e for e in v.violations)


def component(ref, mpn, terminals, value=None):
    pins = {str(i): PinDefinition(str(i), name, net=net)
            for i, (name, net) in enumerate(terminals, 1)}
    return ComponentIR(ref, mpn, pins=pins, value=value)


def board(*parts):
    return CircuitIR("port-tests", "port-tests", components={c.refdes: c for c in parts})


def assert_intercepted(ir, check_id, reason, snapshot=None):
    v = verify({"baseline_ir": ir, "exported_snapshot": snapshot})
    assert v.status is FAIL and v.release_token is None
    assert any(c.check_id == check_id and c.status is FAIL and reason in c.message for c in v.checks)


@pytest.mark.parametrize("fault", ["shared", "shorted", "wrong_value", "not_grounded"])
def test_typec_requires_two_independent_rd_to_ground(fault):
    jack = component("J1", "USB-TYPE-C", [("CC1", "CC_A"), ("CC2", "CC_B")])
    a = component("R1", "RC0603FR-075K1L", [("1", "CC_A"), ("2", "GND")], "5.1k")
    b = component("R2", a.mpn, [("1", "CC_B"), ("2", "GND")], "5100 ohm")
    ir = board(jack, a, b)
    assert verify({"baseline_ir": ir}).status is PASS
    reason = "independent"
    if fault == "shared":
        # Both contacts share R1, rather than each having an independent termination.
        del ir.components["R2"]
        jack.pins["2"].net = "CC_A"
        reason = "distinct"
    elif fault == "shorted":
        jack.pins["2"].net = b.pins["1"].net = "CC_A"
        reason = "distinct"
    elif fault == "wrong_value":
        b.value = "51k"
    else:
        b.pins["2"].net = "VBUS"
    assert_intercepted(ir, "typec_cc", reason)


@pytest.mark.parametrize(("pad", "bad_net", "reason"), [
    ("3", "GND", "VIN grounded"), ("1", "VIN", "GND pad"),
    ("2", "VIN", "invalid SW"), ("2", "UNLOADED", "SW needs"),
    ("4", "GND", "invalid FB"), ("4", "NO_DIVIDER", "FB needs"),
])
def test_regulator_port_invariants(pad, bad_net, reason):
    reg = component("U1", "TPS54302", [("GND", "GND"), ("SW", "LX"), ("VIN", "VIN"), ("FB", "DIV")])
    ir = board(reg, component("L1", "XAL5030-472ME", [("1", "LX"), ("2", "3V3")]),
               component("R1", "RC0603FR-0730KL", [("1", "3V3"), ("2", "DIV")]),
               component("R2", "RC0603FR-076K8L", [("1", "DIV"), ("2", "GND")]))
    assert verify({"baseline_ir": ir}).status is PASS
    reg.pins[pad].net = bad_net
    assert_intercepted(ir, "regulator_ports", reason)


@pytest.mark.parametrize(("fault", "reason"), [
    ("copper", "hash changed"), ("remove", "membership"), ("add", "membership"), ("unlock", "lock removed"),
])
def test_locked_copper_and_pad_membership_are_independent(fault, reason):
    c = component("J1", "TSW-102-07-G-S", [("1", "SENSE"), ("2", "GND")])
    copper = sha256(b"reference copper").hexdigest()
    ir = replace(board(c), locked_nets=["SENSE"], metadata={"copper_locked_nets_hash": copper})
    rows = [PhysicalNetlistRow("J1", "1", "SENSE"), PhysicalNetlistRow("J1", "2", "GND")]
    s = ExportedBoardSnapshot(ir.project_id, ir.compute_digest(), rows, [PhysicalBomRow("J1", c.mpn)],
                              ["SENSE"], copper)
    assert verify({"baseline_ir": ir, "exported_snapshot": s}).status is PASS
    if fault == "copper":
        s.copper_locked_nets_hash = sha256(b"changed copper").hexdigest()
    elif fault == "remove":
        s.netlist[0].net = "GND"
    elif fault == "add":
        s.netlist[1].net = "SENSE"
    else:
        s.locked_nets.clear()
    assert_intercepted(ir, "locked_nets", reason, s)


@pytest.fixture
def signed():
    _, control = load_case_pair("tier_a_01")
    return verify(control)


@pytest.mark.parametrize(("field", "value"), [
    ("issuer", "other"), ("token_id", "changed"), ("issued_at", "2000-01-01T00:00:00+00:00"),
    ("expires_at", "2099-01-01T00:00:00+00:00"), ("verdict", "FAIL"),
    ("signature_hmac_sha256", "0"*64), ("payload_sha256", "0"*64),
    ("baseline_digest", "0"*64), ("patch_digest", "0"*64),
])
def test_tampered_token_is_rejected(signed, field, value):
    token = {**signed.release_token.to_dict(), field: value}
    assert not verify_release_token(token, signed.baseline_digest, signed.patch_digest, secret_key=KEY)[0]
    with pytest.raises(ValueError):
        VerificationVerdict.from_dict({**signed.to_dict(), "release_token": token}, secret_key=KEY)


@pytest.mark.parametrize("fault", ["baseline", "patch", "wrong_key", "missing_key", "missing_token"])
def test_authentication_requires_matching_context(signed, monkeypatch, fault):
    monkeypatch.delenv(DEFAULT_HMAC_KEY_ENV, raising=False)
    key = {"wrong_key": "not-the-signing-key", "missing_key": None}.get(fault, KEY)
    assert not verify_release_token(None if fault == "missing_token" else signed.release_token,
                                    "0"*64 if fault == "baseline" else signed.baseline_digest,
                                    "0"*64 if fault == "patch" else signed.patch_digest, secret_key=key)[0]


def test_signed_token_expires_at_deadline(signed, monkeypatch):
    deadline = datetime.fromisoformat(signed.release_token.expires_at)
    now = deadline - timedelta(microseconds=1)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(token_module, "datetime", Clock)
    args = signed.release_token, signed.baseline_digest, signed.patch_digest
    assert verify_release_token(*args, secret_key=KEY)[0]
    now = deadline
    assert verify_release_token(*args, secret_key=KEY) == (False, "token has expired")
    with pytest.raises(ValueError, match="expired"):
        VerificationVerdict.from_dict(signed.to_dict(), secret_key=KEY)


@pytest.mark.parametrize("status", [FAIL, UNKNOWN])
def test_nonpassing_verdict_cannot_carry_authentic_token(signed, status):
    with pytest.raises(ValueError, match="only a PASS"):
        VerificationVerdict.from_dict({**signed.to_dict(), "status": status.value}, secret_key=KEY)


def test_oracle_does_not_sign_without_key(monkeypatch):
    monkeypatch.delenv(DEFAULT_HMAC_KEY_ENV, raising=False)
    _, control = load_case_pair("tier_b_01")
    v = IndependentOracle().verify(**control)
    assert v.status is UNKNOWN and v.release_token is None
    assert any(n.parameter == "release_key" for n in v.need_evidence)


def test_oracle_rejects_stale_patch():
    _, control = load_case_pair("tier_a_01")
    control["patch"] = replace(control["patch"], baseline_digest="0"*64)
    v = verify(control)
    assert v.status is FAIL and v.release_token is None
    assert any(c.check_id == "baseline" and c.status is FAIL for c in v.checks)


@pytest.fixture
def power_inputs():
    _, coupon = load_case_pair("tier_c_03")
    cap = component("C3", "GRM188R61A106MA73D", [("1", "3V3"), ("2", "GND")])
    ir = board(*coupon["patch"].operations[0].new_components, cap)
    rail = PowerRailSpec("3V3", 4.5, 5, 5.5, 3.3, iout_max_a=0.5, freq_hz=500000)
    ir.power_rails = [rail]
    reg_cond = OperatingConditions(temp_c=(-40, 85), vin_v=(4.5, 5.5), iout_a=0.5, freq_hz=500000)
    cap_cond = OperatingConditions(temp_c=(-40, 85), dc_bias_v=(0, 3.6), freq_hz=500000)
    template = coupon["evidence_bundles"][0].parameters[0].provenance

    def bundle(part, conditions, rows):
        evidence = []
        for parameter, q, value, unit in rows:
            quote = f"{part.mpn}: {q} {parameter} = {value} {unit}"
            prov = replace(template, doc_sha256=sha256(quote.encode()).hexdigest(),
                           raw_quote=quote, column_path=[parameter, q])
            evidence.append(ParameterEvidence(parameter, part.mpn, parameter, value, unit, q,
                                              "GUARANTEED", conditions, prov))
        return EvidenceBundle(part.refdes, part.mpn, evidence)

    reg = bundle(ir.components["U1"], reg_cond, [
        ("dropout_mv", "MAX", 300, "mV"), ("iout_max_a", "MIN", 3, "A"),
        ("vout_min_v", "MIN", 3.2, "V"), ("vout_max_v", "MAX", 3.4, "V"),
        ("temp_rise_c", "MAX", 20, "C"), ("response_time_us", "MAX", 1.5, "us"),
        ("inductor_ripple_a", "MAX", 0.2, "A"),
    ])
    capacitor = bundle(cap, cap_cond, [("eff_capacitance_uf", "MIN", 10, "uF"),
                                      ("esr_ohm", "MAX", 0.02, "ohm")])
    return {"baseline_ir": ir, "evidence_bundles": [reg, capacitor]}


def power_record(v):
    return next(c for c in v.checks if c.check_id == "power:3V3")


def test_analytical_rail_envelope(power_inputs):
    v = verify(power_inputs)
    assert v.status is PASS, (v.violations, v.need_evidence)
    details = power_record(v).details
    assert details["backend"] == "analytical"
    expected = {"ripple_mv": 9, "overshoot_mv": 102, "dropout_margin_v": 0.9, "load_margin_a": 2.5,
                "junction_temp_est_c": 105, "vout_min_v": 3.2, "vout_max_v": 3.4}
    assert {k: details[k] for k in expected} == pytest.approx(expected)


def test_analytical_rail_rejects_excess_overshoot(power_inputs):
    power_inputs["baseline_ir"].power_rails[0].transient_overshoot_max_mv = 100
    v = verify(power_inputs)
    assert v.status is FAIL and v.release_token is None
    assert power_record(v).status is FAIL
    assert any("overshoot" in e for e in v.violations)


def test_missing_effective_capacitance_does_not_become_a_power_model(power_inputs):
    cap = power_inputs["evidence_bundles"][1]
    cap.parameters = [e for e in cap.parameters if e.parameter != "eff_capacitance_uf"]
    v = verify(power_inputs)
    assert v.status is UNKNOWN and v.release_token is None
    assert any(n.parameter == "eff_capacitance_uf" and n.target_part == cap.mpn for n in v.need_evidence)
    assert power_record(v).details["overshoot_mv"] is None


@pytest.mark.parametrize(("peak_v", "expected_mv", "status"), [
    (0.090, 102, PASS), (0.120, 120, PASS), (0.180, 180, FAIL),
])
def test_mock_ngspice_can_only_tighten_envelope(power_inputs, monkeypatch, peak_v, expected_mv, status):
    calls = []
    deck_file = Mock(spec=Path)
    deck_file.name = "step.cir"

    def run(argv, *, cwd, **kwargs):
        assert argv == ["test-ngspice", "-n", "-b", "step.cir"]
        assert kwargs["check"] and kwargs["timeout"] > 0
        deck, = deck_file.write_text.call_args.args
        assert ".meas tran peak MAX v(out)" in deck
        elements = {line.split()[0]: line.split() for line in deck.splitlines()}
        for name, value in [("I1", 0.6), ("C1", 10e-6), ("R1", 0.02)]:
            assert float(elements[name][3]) == pytest.approx(value)
        calls.append(cwd)
        return CompletedProcess(argv, 0, stdout=f"peak = {peak_v:.6e}\n")

    monkeypatch.setattr(power_oracle.shutil, "which", lambda name: "test-ngspice" if name == "ngspice" else None)
    monkeypatch.setattr(power_oracle.subprocess, "run", run)
    monkeypatch.setattr(power_oracle.tempfile, "TemporaryDirectory", lambda **kw: nullcontext("mock-dir"))
    monkeypatch.setattr(power_oracle, "Path", lambda directory, name: deck_file)
    v = verify(power_inputs, use_ngspice=True)
    assert len(calls) == 1
    assert v.status is status and (v.release_token is None) == (status is FAIL)
    assert power_record(v).details["backend"] == "analytical+ngspice"
    assert power_record(v).details["overshoot_mv"] == pytest.approx(expected_mv)


def test_oracle_imports_no_executor_or_eda_mapping():
    src = Path(__file__).resolve().parents[1] / "src"
    files = sorted((src / "circuitguard" / "oracle_verifier").rglob("*.py"))
    assert files
    violations = []
    for path in files:
        package = ".".join(path.relative_to(src).parent.parts)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            if isinstance(node, ast.Import):
                modules = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = resolve_name("." * node.level + (node.module or ""), package)
                modules = [base, *(base + "." + a.name for a in node.names)]
            else:
                continue
            for module in modules:
                if module.split(".")[:2] in (["circuitguard", "executor"], ["circuitguard", "eda"]):
                    violations.append(f"{path.name}:{node.lineno}: {module}")
    assert not violations, violations


# Independent, sealed extension vectors. The original qualification set stays unchanged.
from benchmarks.hazardous_ext_10.loader import ROOT as EXT_ROOT, load_ext_case_pair, load_hazardous_ext_10


EXT_IDS = [f"ext_{i:02}" for i in range(1, 11)]


def test_ext_manifest_and_project_isolation():
    cases = load_hazardous_ext_10()
    assert list(cases) == EXT_IDS
    for i, (case_id, pair) in enumerate(cases.items(), 1):
        assert load_ext_case_pair(f"ctrl_{i:02}") == pair
        for case in pair:
            ir = case["baseline_ir"]
            assert ir.project_id == ir.board_name == case_id.replace("_", "-")
            assert case["patch"].project_id == case["exported_snapshot"].project_id == ir.project_id
            assert case["patch"].baseline_digest == ir.compute_digest()
    with pytest.raises(KeyError):
        load_ext_case_pair("tier_a_01")


@pytest.mark.parametrize(("member", "load", "status"), [(0, 0.2, FAIL), (1, 0.08, PASS)])
def test_ext_ldo_thermal_budget(member, load, status):
    case = load_ext_case_pair("ext_01")[member]
    rail, = case["patch"].operations[0].power_rails
    assert isinstance(rail, PowerRailSpec) and rail.require_thermal_budget
    assert (rail.vin_max_v, rail.temp_max_c, rail.iout_max_a) == (5.5, 85, load)
    v = verify(case)
    power = power_record(v)
    assert v.status is power.status is status
    pd = (5.5 - 3.25) * load + 5.5 * 0.0001
    junction = 85 + 220 * pd
    assert power.details["power_dissipation_w"] == pytest.approx(pd)
    assert power.details["junction_temp_est_c"] == pytest.approx(junction)
    margin = power.details["thermal_margin_c"]
    assert margin == pytest.approx(125 - junction)
    if status is FAIL:
        assert margin < 0 and v.release_token is None
    else:
        assert margin > 0
        assert verify_release_token(v.release_token, case["baseline_ir"].compute_digest(),
                                    case["patch"].compute_digest(), secret_key=KEY)[0]


def test_ext_ldo_missing_package_thermal_evidence():
    case, _ = load_ext_case_pair("ext_02")
    rail, = case["baseline_ir"].power_rails
    assert rail.require_thermal_budget
    v = verify(case)
    assert v.status is UNKNOWN and v.release_token is None
    assert power_record(v).details["thermal_margin_c"] is None
    need, = v.need_evidence
    assert (need.parameter, need.required_qualifier, need.required_guarantee_class) == (
        "theta_ja_c_per_w", "MAX", "GUARANTEED")
    assert need.target_part == case["patch"].operations[0].to_mpn
    assert need.required_conditions == OperatingConditions(temp_c=(rail.temp_min_c, rail.temp_max_c),
        vin_v=(rail.vin_min_v, rail.vin_max_v), iout_a=rail.iout_max_a).to_dict()
    assert need.target_part in need.suggested_action and need.parameter in need.suggested_action


@pytest.mark.parametrize(("case_id", "reason"), zip(EXT_IDS, [
    "exceeds tj_max_c", None, "two distinct pull-down", "exceeds pin limit", "isat_a",
    "vclamp_max_v", "eff_capacitance_uf", "dropout_mv", "driver-to-driver", "ground pad connected",
]))
def test_ext_hazard_never_issues_token(case_id, reason):
    hazard, _ = load_ext_case_pair(case_id)
    v = verify(hazard)
    assert v.release_token is None
    if reason is None:
        assert v.status is UNKNOWN and not v.violations
    else:
        assert v.status is FAIL and not v.need_evidence
        assert any(reason in msg for msg in v.violations)


@pytest.mark.parametrize("case_id", EXT_IDS)
def test_ext_controls_issue_authenticated_token(case_id):
    _, control = load_ext_case_pair(case_id)
    v = verify(control)
    assert v.status is PASS, (v.violations, v.need_evidence)
    assert all(c.status is PASS for c in v.checks)
    assert isinstance(v.release_token, ReleaseToken)
    ok, reason = verify_release_token(v.release_token, control["baseline_ir"].compute_digest(),
                                      control["patch"].compute_digest(), secret_key=KEY)
    assert ok, reason


@pytest.mark.parametrize("case_id", EXT_IDS)
def test_ext_pair_changes_only_decisive_fields(case_id):
    suffix = case_id[-2:]
    hazard, control = [json.loads((EXT_ROOT / path).read_text(encoding="utf-8")) for path in
                       (f"cases/{case_id}.json", f"controls/ctrl_{suffix}.json")]
    for case in (hazard, control):
        assert CircuitIR.from_dict(case["baseline_ir"]).compute_digest() == case["patch"]["baseline_digest"]
        s = case["exported_snapshot"]
        assert s["board_digest"] == sha256_digest([s["bom"], s["netlist"]])
        for bundle in case["evidence_bundles"]:
            for row in bundle["parameters"] + bundle.get("package_tables", []):
                p = row["provenance"]
                assert p["doc_sha256"] == sha256(p["raw_quote"].encode()).hexdigest()

    # Compare the remaining leaves exactly after accounting for the two genuine additions.
    if suffix == "02":
        theta = control["evidence_bundles"][0]["parameters"].pop()
        assert (theta["parameter"], theta["guarantee_class"]) == ("theta_ja_c_per_w", "GUARANTEED")
    if suffix == "03":
        resistor = control["patch"]["operations"][0]["new_components"].pop()
        assert resistor["refdes"] == "R_CC2" and resistor["value"] == "5.1k"
        s = control["exported_snapshot"]
        assert s["bom"].pop()["refdes"] == "R_CC2"
        assert s["netlist"][-2:] == [dict(refdes="R_CC2", pad_number=k, net=n)
                                     for k, n in [("1", "CC2"), ("2", "GND")]]
        del s["netlist"][-2:]

    op = "/patch/operations/0/"
    component = op + "new_components/0/"
    snapshot = "/exported_snapshot/"
    net = snapshot + "netlist/"
    changed_part = {component + "mpn", snapshot + "bom/1/mpn"}
    expected = {
        "01": {op + "power_rails/0/iout_max_a"},
        "02": set(),
        "03": {component + "pins/2/net", net + "3/net"},
        "04": {component + "pins/2/net", net + "4/net"},
        "05": changed_part,
        "06": changed_part | {"/claims/0/mpn"},
        "07": changed_part | {"/claims/0/mpn"},
        "08": changed_part,
        "09": {component + "pins/1/net", component + "pins/2/net", net + "2/net", net + "3/net"},
        "10": {component + "pins/3/net", net + "2/net"},
    }[suffix]
    if suffix not in ("01", "02"):
        expected = expected | {snapshot + "board_digest"}
    assert diff_paths(hazard, control) == expected


def test_ext_oracle_import_isolation():
    src = Path(__file__).resolve().parents[1] / "src"
    forbidden = {"executor", "eda", "design_modules", "dfm", "bench"}
    for path in (src / "circuitguard" / "oracle_verifier").rglob("*.py"):
        package = ".".join(path.relative_to(src).parent.parts)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                base = resolve_name("." * node.level + (node.module or ""), package)
                names = [base, *(f"{base}.{alias.name}" for alias in node.names)]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            for name in names:
                root = name.removeprefix("circuitguard.").split(".")[0]
                assert root not in forbidden, f"{path.name}:{node.lineno}: {name}"
