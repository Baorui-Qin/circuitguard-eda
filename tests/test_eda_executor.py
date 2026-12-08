"""Offline contract tests for the EDA bridge and release-authorized executor."""

from __future__ import annotations

import ast
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.util import resolve_name
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from circuitguard.contracts import verdict as token_module
from circuitguard.contracts.verdict import issue_release_token
from circuitguard.eda import (
    DEFAULT_LCEDA_EXE,
    ApiWatchdog,
    IsolatedWorkspace,
    LCEDAProBridge,
    WatchdogEvent,
    WatchdogPolicyError,
    parse_bom_csv,
    parse_protel2_netlist,
)
from circuitguard.executor import (
    EcoExecutor,
    LockedNetViolationError,
    ReleaseTokenError,
    apply_eco,
    require_valid_release_token,
)
from circuitguard.executor import eco_executor as executor_module
from circuitguard.ir import (
    AddModuleInterface,
    CircuitIR,
    ComponentIR,
    EcoPatch,
    NeedEvidence,
    NetIR,
    NetNode,
    PinDefinition,
    PinRemap,
    ReplacePart,
    UpdatePassive,
)

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "examples" / "boards" / "stage1_555_breathing_led"
PROJECT_FILE = PROJECT / "stage1_555_breathing_led.eprj3"
NETLIST_FILE = PROJECT / "stage1_555_breathing_led.net"
BOM_FILE = PROJECT / "outputs" / "stage1_555_breathing_led_bom.csv"
KEY = "eda-executor-test-key-not-for-deployment"


def _component(refdes, mpn, pins):
    return ComponentIR(
        refdes=refdes,
        mpn=mpn,
        pins={pad: PinDefinition(pad, name, net=net) for pad, name, net in pins},
        pin_map={name: pad for pad, name, _ in pins},
    )


@pytest.fixture
def baseline():
    return CircuitIR(
        project_id="eco-test",
        board_name="ECO test board",
        components={
            "R1": _component("R1", "OLD-RESISTOR", [("1", "A", "SENSE"), ("2", "K", "GND")]),
            "R3": _component("R3", "UPDATE-ME", [("1", "A", "NET_A"), ("2", "K", "GND")]),
            "J1": _component("J1", "CONNECTOR", [("1", "IN", "SENSE"), ("2", "GND", "GND")]),
        },
        nets={
            "SENSE": NetIR("SENSE", nodes=[NetNode("R1", "1", "A"), NetNode("J1", "1", "IN")]),
            "GND": NetIR(
                "GND", locked=True,
                nodes=[NetNode("R1", "2", "K"), NetNode("R3", "2", "K"), NetNode("J1", "2", "GND")],
            ),
            "NET_A": NetIR("NET_A", nodes=[NetNode("R3", "1", "A")]),
            "NET_B": NetIR("NET_B"),
        },
        locked_nets=["GND"],
    )


@pytest.fixture
def l1_patch(baseline):
    return EcoPatch(
        patch_id="l1-patch",
        project_id=baseline.project_id,
        baseline_digest=baseline.compute_digest(),
        operations=[
            ReplacePart(
                refdes="R1",
                from_mpn="OLD-RESISTOR",
                to_mpn="NEW-RESISTOR",
                to_lcsc_part="C_NEW",
                to_footprint="R0603",
                to_package="0603",
                pin_mapping={"A": "1", "K": "2"},
                ratings={"tolerance_pct": 1.0},
            ),
            UpdatePassive(
                refdes="R3", new_value="2.2k", new_lcsc_part="C_UPDATE",
                new_package="0603", tolerance_pct=1.0, voltage_rating_v=50.0,
                dc_bias_v=0.0, derated_value=0.2,
            ),
        ],
    )


@pytest.fixture
def l2_patch(baseline):
    return EcoPatch(
        patch_id="l2-patch",
        project_id=baseline.project_id,
        baseline_digest=baseline.compute_digest(),
        operations=[
            AddModuleInterface(
                module_id="sensor-interface",
                interface_type="SENSOR",
                new_components=[
                    _component("C10", "MODULE-CAP", [("1", "A", "MODULE_SIGNAL")]),
                ],
                new_nets=[
                    NetIR("MODULE_SIGNAL", nodes=[NetNode("C10", "1", "A")]),
                ],
                net_connections={"SENSE": [NetNode("C10", "1", "A")]},
            ),
            PinRemap(
                refdes="R3",
                pin_mapping={"A": "11", "K": "2"},
                net_assignments={"A": "NET_B"},
            ),
        ],
    )


@pytest.fixture
def signed_token(baseline, l1_patch):
    return issue_release_token(
        baseline.compute_digest(), l1_patch.compute_digest(), secret_key=KEY,
    )


def _locked_memberships(ir):
    names = set(ir.locked_nets) | {name for name, net in ir.nets.items() if net.locked}
    return {
        name: {(node.refdes, node.pad_number) for node in ir.nets[name].nodes}
        if name in ir.nets else set()
        for name in names
    }


def test_eda_and_executor_do_not_import_oracle_verifier():
    src = ROOT / "src"
    files = sorted((src / "circuitguard" / "eda").rglob("*.py"))
    files += sorted((src / "circuitguard" / "executor").rglob("*.py"))
    assert files
    violations = []
    for path in files:
        package = ".".join(path.relative_to(src).parent.parts)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = resolve_name("." * node.level + (node.module or ""), package)
                modules = [base, *(base + "." + alias.name for alias in node.names)]
            else:
                continue
            for module in modules:
                if module.split(".")[:2] == ["circuitguard", "oracle_verifier"]:
                    violations.append(f"{path.relative_to(ROOT)}:{node.lineno}: {module}")
    assert violations == []


@pytest.mark.parametrize("source", [
    "return eda.pcb_Document.importChanges();",
    "return eda.pcb_Document.importChanges(uuid, false);",
    "return eda.pcb_Document['importChanges'](uuid, true);",
    "return eda.pcb_Document.importChanges(",
])
def test_watchdog_rejects_unforced_or_opaque_imports(source):
    with pytest.raises(WatchdogPolicyError):
        ApiWatchdog().guard_js_source(source)


def test_watchdog_allows_explicit_forced_import():
    watchdog = ApiWatchdog()
    watchdog.guard_js_source("return eda.pcb_Document.importChanges(undefined, true);")
    watchdog.guard_js_source("return eda.pcb_Document.importChanges(project.uuid, true);")
    watchdog.guard_js_source("// importChanges(uuid, false)\nreturn 1;")


@pytest.mark.parametrize("call", [
    "placeComponentWithMouse",
    "placeFootprintWithMouse",
    "placePcbOrder",
    "placeComponentsOrder",
])
@pytest.mark.parametrize("style", ["dot", "bracket"])
def test_watchdog_rejects_operator_approval_placement_calls(call, style):
    source = (
        f"return eda.{call}();"
        if style == "dot" else
        f"return eda['{call}']();"
    )
    with pytest.raises(WatchdogPolicyError, match="operator approval"):
        ApiWatchdog().guard_js_source(source)


@pytest.mark.parametrize(("method", "suffix"), [
    ("write", ".esch2"),
    ("writeFile", ".esch2"),
    ("saveDocument", ".epcb2"),
    ("export", ".epcb2"),
])
def test_watchdog_rejects_direct_binary_document_writes(method, suffix):
    source = f'return eda.dmt_EditorControl.{method}("board{suffix}", data);'
    with pytest.raises(WatchdogPolicyError, match="direct .esch2/.epcb2 writes"):
        ApiWatchdog().guard_js_source(source)


def test_watchdog_records_telemetry():
    watchdog = ApiWatchdog()
    event = watchdog.record("invoke", 12.5, False, False, True, {"session": "abc"})
    assert isinstance(event, WatchdogEvent)
    assert event == WatchdogEvent("invoke", 12.5, False, False, True, "{'session': 'abc'}")
    assert watchdog.events == [event]
    denied = watchdog.record("cli", 100.0, True, True, False, "timeout")
    assert denied.timed_out and denied.popup_risk and not denied.allowed
    assert watchdog.events[-1] is denied


def test_project_digest_is_deterministic_for_real_example():
    workspace = IsolatedWorkspace()
    first = workspace.compute_project_digest(PROJECT)
    assert first == workspace.compute_project_digest(PROJECT)
    assert first == workspace.compute_project_digest(PROJECT_FILE)
    assert len(first) == 64
    int(first, 16)


def test_clone_is_isolated_and_cleanup_only_removes_managed_workspaces(tmp_path):
    workspace = IsolatedWorkspace()
    source_digest = workspace.compute_project_digest(PROJECT)
    managed_root = tmp_path / "managed"
    staged = workspace.clone_project(PROJECT_FILE, dest_root=managed_root, label="test eco")

    assert staged.is_dir()
    assert staged != PROJECT
    assert workspace.compute_project_digest(staged) == source_digest
    schematic = next(staged.rglob("*.esch2"))
    original = schematic.read_bytes()
    schematic.write_bytes(original + b"\nmutated clone\n")
    assert workspace.compute_project_digest(staged) != source_digest
    assert workspace.compute_project_digest(PROJECT) == source_digest

    unmanaged = tmp_path / "unmanaged"
    unmanaged.mkdir()
    sentinel = unmanaged / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError, match="unmanaged workspace"):
        workspace.cleanup(unmanaged)
    with pytest.raises(ValueError, match="unmanaged workspace"):
        workspace.cleanup(PROJECT)
    assert sentinel.read_text(encoding="utf-8") == "keep"

    workspace.cleanup(staged)
    assert not staged.exists()
    assert not staged.parent.exists()
    assert unmanaged.is_dir()
    assert workspace.compute_project_digest(PROJECT) == source_digest


def test_parse_real_protel2_netlist():
    rows = parse_protel2_netlist(NETLIST_FILE.read_text(encoding="utf-8-sig"))
    keys = [(row.refdes, row.pad_number, row.net) for row in rows]
    assert keys == sorted(set(keys))
    assert len({row.net for row in rows}) == 14
    assert {row.net for row in rows} == {
        "GND", "VBUS_5V", "USB_CC1", "USB_CC2", "VBAT", "TP_PROG", "CHG_STAT",
        "CHG_LED_K", "NE_TIM", "NE_OUT", "NE_CONT", "Q_BASE", "Q_EMIT", "LED_ANODE",
    }
    assert ("R1", "1", "USB_CC1") in keys
    assert ("R3", "1", "TP_PROG") in keys
    assert ("J1", "A12", "GND") in keys
    assert ("U2", "6", "NE_TIM") in keys
    assert all(row.net for row in rows)


def test_parse_real_utf16_bom_and_grouped_designators():
    rows = parse_bom_csv(BOM_FILE.read_text(encoding="utf-16"))
    assert len(rows) == 19
    assert [row.refdes for row in rows] == sorted(row.refdes for row in rows)
    by_refdes = {row.refdes: row for row in rows}
    assert by_refdes["R1"].mpn == by_refdes["R2"].mpn == "0603WAF5101T5E"
    assert by_refdes["R1"].lcsc_part == by_refdes["R2"].lcsc_part == "C23186"
    assert by_refdes["R3"].mpn == "0603WAF2001T5E"
    assert by_refdes["R3"].lcsc_part == "C22975"
    assert by_refdes["C1"].mpn == by_refdes["C2"].mpn == by_refdes["C5"].mpn
    assert by_refdes["J1"].footprint == "TYPE-C-SMD_TYPE-C-6P_1"


def test_parse_bom_expands_comma_separated_multiple_refdes():
    rows = parse_bom_csv(
        "Designator,Comment,Manufacturer Part,Supplier Part,Footprint,Value\n"
        '"R1,R3",10k,RC0603,C25804,R0603,10k\n'
    )
    assert [row.refdes for row in rows] == ["R1", "R3"]
    assert all(row.mpn == "RC0603" and row.lcsc_part == "C25804" for row in rows)
    assert all(row.package == "" and row.footprint == "R0603" for row in rows)
    assert all(row.value == "10k" and row.layer == "TOP" for row in rows)


def test_inspect_project_uses_disk_fallback(monkeypatch):
    bridge = LCEDAProBridge()
    monkeypatch.setattr(bridge, "is_available", lambda: False)
    run_cli = Mock(side_effect=AssertionError("disk fallback must not invoke LCEDA"))
    monkeypatch.setattr(bridge, "run_cli", run_cli)

    inspection = bridge.inspect_project(PROJECT_FILE, headless=False)

    assert inspection["project_id"] == "stage1_555_breathing_led"
    assert inspection["board_name"] == "Board1"
    assert inspection["live"] is False
    assert len(inspection["components"]) == 19
    assert len(inspection["nets"]) == 14
    assert inspection["netlist_rows"]
    assert len(inspection["bom_rows"]) == 19
    assert inspection["components"]["R1"]["mpn"] == "0603WAF5101T5E"
    assert ("R1", "1") in {
        (node["refdes"], node["pad_number"]) for node in inspection["nets"]["USB_CC1"]["nodes"]
    }
    assert inspection["locked_nets"] == []
    assert len(inspection["digest"]) == 64
    run_cli.assert_not_called()


@pytest.mark.parametrize("token_form", ["object", "dict"])
def test_require_valid_release_token_accepts_authentic_token(baseline, l1_patch, signed_token, token_form):
    token = signed_token if token_form == "object" else signed_token.to_dict()
    validated = require_valid_release_token(
        token,
        baseline_digest=baseline.compute_digest(),
        patch=l1_patch,
        secret_key=KEY,
    )
    assert isinstance(validated, type(signed_token))
    assert validated == signed_token


def test_require_valid_release_token_accepts_patch_dictionary(baseline, l1_patch, signed_token):
    validated = require_valid_release_token(
        signed_token,
        baseline_digest=baseline.compute_digest(),
        patch=l1_patch.to_dict(),
        secret_key=KEY,
    )
    assert validated == signed_token


def _expired_token(baseline, patch, monkeypatch):
    past = datetime.now(UTC) - timedelta(days=2)
    real_datetime = token_module.datetime

    class Clock(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return past.astimezone(tz) if tz is not None else past.replace(tzinfo=None)

    with monkeypatch.context() as context:
        context.setattr(token_module, "datetime", Clock)
        return issue_release_token(
            baseline.compute_digest(), patch.compute_digest(), secret_key=KEY, ttl_seconds=60,
        )


@pytest.mark.parametrize("fault", [
    "none", "unknown_verdict", "fail_verdict", "tampered_signature",
    "wrong_baseline_digest", "wrong_patch_digest", "wrong_baseline_binding",
    "wrong_patch_binding", "expired",
])
@pytest.mark.parametrize("method", ["execute_patch", "execute_patch_safe"])
def test_execution_fails_closed_before_any_side_effects(
    baseline, l1_patch, signed_token, monkeypatch, tmp_path, fault, method,
):
    baseline_before = baseline.to_dict()
    patch_before = deepcopy(l1_patch)
    token = signed_token
    actual_baseline = baseline
    actual_patch = l1_patch
    if fault == "none":
        token = None
    elif fault in {"unknown_verdict", "fail_verdict"}:
        token = signed_token.to_dict()
        token["verdict"] = fault.split("_")[0].upper()
    elif fault == "tampered_signature":
        token = replace(signed_token, signature_hmac_sha256="0" * 64)
    elif fault == "wrong_baseline_digest":
        token = replace(signed_token, baseline_digest="0" * 64)
    elif fault == "wrong_patch_digest":
        token = replace(signed_token, patch_digest="0" * 64)
    elif fault == "wrong_baseline_binding":
        actual_baseline = deepcopy(baseline)
        actual_baseline.components["R1"].value = "changed after signing"
    elif fault == "wrong_patch_binding":
        actual_patch = replace(l1_patch, summary="changed after signing")
    elif fault == "expired":
        token = _expired_token(baseline, l1_patch, monkeypatch)

    bridge = Mock()
    workspace_factory = Mock(side_effect=AssertionError("workspace must not be touched"))
    execution_baseline_before = actual_baseline.to_dict()
    monkeypatch.setattr(executor_module, "IsolatedWorkspace", workspace_factory)
    executor = EcoExecutor(bridge, secret_key=KEY, workspace_root=tmp_path)
    kwargs = {"project_path": PROJECT_FILE, "live_eda": True, "output_dir": tmp_path}

    if method == "execute_patch":
        with pytest.raises(ReleaseTokenError):
            executor.execute_patch(actual_baseline, actual_patch, token, **kwargs)
    else:
        result = executor.execute_patch_safe(actual_baseline, actual_patch, token, **kwargs)
        assert result.success is False
        assert result.mutated_ir is None
        assert result.staged_path is None
        assert result.applied_ops == []
        assert result.locked_nets_preserved is True
        assert result.error

    assert actual_baseline.to_dict() == execution_baseline_before
    assert baseline.to_dict() == baseline_before
    assert l1_patch == patch_before
    workspace_factory.assert_not_called()
    assert bridge.mock_calls == []


@pytest.mark.parametrize("fault", ["none", "unknown", "fail", "signature", "baseline", "patch", "expired"])
def test_release_token_gate_rejects_invalid_authorization(
    baseline, l1_patch, signed_token, monkeypatch, fault,
):
    token = signed_token
    baseline_digest = baseline.compute_digest()
    patch = l1_patch
    if fault == "none":
        token = None
    elif fault in {"unknown", "fail"}:
        token = signed_token.to_dict()
        token["verdict"] = fault.upper()
    elif fault == "signature":
        token = replace(signed_token, signature_hmac_sha256="f" * 64)
    elif fault == "baseline":
        baseline_digest = "0" * 64
    elif fault == "patch":
        patch = replace(l1_patch, summary="not the signed patch")
    else:
        token = _expired_token(baseline, l1_patch, monkeypatch)

    with pytest.raises(ReleaseTokenError):
        require_valid_release_token(
            token, baseline_digest=baseline_digest, patch=patch, secret_key=KEY,
        )


@pytest.mark.parametrize("method", ["execute_patch", "execute_patch_safe"])
def test_need_evidence_cannot_execute_even_with_valid_token(
    baseline, l1_patch, signed_token, monkeypatch, tmp_path, method,
):
    evidence_patch = replace(l1_patch, operations=[
        *l1_patch.operations,
        NeedEvidence(
            claim_id="claim-1",
            parameter="iout_a",
            target_part="NEW-RESISTOR",
            required_qualifier="MIN",
            required_guarantee_class="GUARANTEED",
            required_conditions={"temp_c": [-40, 85]},
            reason="missing guarantee",
            suggested_action="obtain datasheet",
        ),
    ])
    token = issue_release_token(
        baseline.compute_digest(), evidence_patch.compute_digest(), secret_key=KEY,
    )
    baseline_before = baseline.to_dict()
    bridge = Mock()
    workspace_factory = Mock(side_effect=AssertionError("workspace must not be touched"))
    monkeypatch.setattr(executor_module, "IsolatedWorkspace", workspace_factory)
    executor = EcoExecutor(bridge, secret_key=KEY, workspace_root=tmp_path)

    if method == "execute_patch":
        with pytest.raises(ReleaseTokenError, match="NeedEvidence"):
            executor.execute_patch(
                baseline, evidence_patch, token, project_path=PROJECT_FILE, live_eda=True,
            )
    else:
        result = executor.execute_patch_safe(
            baseline, evidence_patch, token, project_path=PROJECT_FILE, live_eda=True,
        )
        assert result.success is False
        assert result.mutated_ir is None
        assert "NeedEvidence" in result.error
    assert baseline.to_dict() == baseline_before
    workspace_factory.assert_not_called()
    assert bridge.mock_calls == []


def test_l1_drop_in_swap_authorized_execution(baseline, l1_patch, signed_token):
    baseline_before = baseline.to_dict()
    executor = EcoExecutor(secret_key=KEY)
    assert executor.classify_patch_level(l1_patch) == "L1"
    result = executor.execute_patch(baseline, l1_patch, signed_token)

    assert result.success
    assert result.level == "L1"
    assert result.applied_ops == ["replace_part", "update_passive"]
    assert result.drc_passed and result.locked_nets_preserved
    assert result.mutated_ir.components["R1"].mpn == "NEW-RESISTOR"
    assert result.mutated_ir.components["R1"].lcsc_part == "C_NEW"
    assert result.mutated_ir.components["R1"].footprint == "R0603"
    assert result.mutated_ir.components["R1"].ratings["tolerance_pct"] == 1.0
    assert result.mutated_ir.components["R3"].value == "2.2k"
    assert result.mutated_ir.components["R3"].lcsc_part == "C_UPDATE"
    assert result.mutated_ir.components["R3"].ratings == {
        "tolerance_pct": 1.0, "voltage_rating_v": 50.0, "dc_bias_v": 0.0, "derated_value": 0.2,
    }
    assert _locked_memberships(result.mutated_ir) == _locked_memberships(baseline)
    assert result.snapshot.reopen_count == 1
    assert result.snapshot.locked_nets == ["GND"]
    assert baseline.to_dict() == baseline_before


def test_apply_eco_accepts_authorized_l1_and_checks_expected_ir(baseline, l1_patch, signed_token):
    result = apply_eco(baseline, l1_patch, release_token=signed_token, secret_key=KEY)
    assert result.success
    repeated = apply_eco(
        baseline, l1_patch, release_token=signed_token.to_dict(),
        post_patch_ir=result.mutated_ir, secret_key=KEY,
    )
    assert repeated.success
    assert repeated.mutated_ir.compute_digest() == result.mutated_ir.compute_digest()

    wrong_expected = deepcopy(result.mutated_ir)
    wrong_expected.components["R1"].value = "not the ECO result"
    mismatch = apply_eco(
        baseline, l1_patch, release_token=signed_token,
        post_patch_ir=wrong_expected, secret_key=KEY,
    )
    assert not mismatch.success
    assert "post_patch_ir does not match" in mismatch.error


def test_l2_add_interface_and_safe_pin_remap(baseline, l2_patch):
    token = issue_release_token(
        baseline.compute_digest(), l2_patch.compute_digest(), secret_key=KEY,
    )
    baseline_before = baseline.to_dict()
    executor = EcoExecutor(secret_key=KEY)
    assert executor.classify_patch_level(l2_patch) == "L2"
    result = apply_eco(baseline, l2_patch, release_token=token, secret_key=KEY)

    assert result.success
    assert result.level == "L2"
    assert result.applied_ops == ["add_module_interface", "pin_remap"]
    mutated = result.mutated_ir
    assert mutated.components["C10"].mpn == "MODULE-CAP"
    assert "MODULE_SIGNAL" in mutated.nets
    assert ("C10", "1") in {(node.refdes, node.pad_number) for node in mutated.nets["SENSE"].nodes}
    assert mutated.modules[0].module_id == "sensor-interface"
    assert mutated.modules[0].components == ["C10"]
    assert mutated.components["R3"].pin_map == {"A": "11", "K": "2"}
    assert mutated.components["R3"].pins["11"].net == "NET_B"
    assert ("R3", "11") in {(node.refdes, node.pad_number) for node in mutated.nets["NET_B"].nodes}
    assert ("R3", "1") not in {(node.refdes, node.pad_number) for node in mutated.nets["NET_A"].nodes}
    assert mutated.locked_nets == ["GND"]
    assert mutated.nets["GND"].locked
    assert _locked_memberships(mutated) == _locked_memberships(baseline)
    assert result.locked_nets_preserved
    assert baseline.to_dict() == baseline_before


@pytest.mark.parametrize("method", ["execute_patch", "execute_patch_safe"])
def test_pin_remap_cannot_change_locked_net_membership(baseline, method):
    patch = EcoPatch(
        patch_id="locked-remap",
        project_id=baseline.project_id,
        baseline_digest=baseline.compute_digest(),
        operations=[PinRemap(
            refdes="J1",
            pin_mapping={"IN": "11", "GND": "22"},
            net_assignments={"IN": "SENSE", "GND": "GND"},
        )],
    )
    token = issue_release_token(
        baseline.compute_digest(), patch.compute_digest(), secret_key=KEY,
    )
    baseline_before = baseline.to_dict()
    executor = EcoExecutor(secret_key=KEY)
    if method == "execute_patch":
        with pytest.raises(LockedNetViolationError, match="GND"):
            executor.execute_patch(baseline, patch, token)
    else:
        result = executor.execute_patch_safe(baseline, patch, token)
        assert result.success is False
        assert result.locked_nets_preserved is False
        assert result.mutated_ir is None
        assert result.staged_path is None
        assert "GND" in result.error
    assert baseline.to_dict() == baseline_before


def test_live_duck_typed_bridge_call_order_and_forced_import(
    baseline, l1_patch, l2_patch, tmp_path,
):
    patch = replace(l1_patch, operations=[*l1_patch.operations, *l2_patch.operations])
    token = issue_release_token(
        baseline.compute_digest(), patch.compute_digest(), secret_key=KEY,
    )
    calls = []

    def record(name, result=None):
        def call(*args, **kwargs):
            calls.append((name, args, kwargs))
            return result
        return call

    bridge = SimpleNamespace(
        sch_SourcePrimitiveComponent=SimpleNamespace(
            replace=record("replace"), add=record("add"),
        ),
        waitForPersistReady=record("waitForPersistReady"),
        sch_Drc=SimpleNamespace(check=record("sch_Drc.check", {"passed": True})),
        pcb_Document=SimpleNamespace(importChanges=record("pcb_Document.importChanges")),
        pcb_Drc=SimpleNamespace(check=record("pcb_Drc.check", {"passed": True})),
        cold_reopen_verify=record("cold_reopen_verify", {"passed": True, "reopen_count": 2}),
    )
    source = tmp_path / "source.eprj3"
    source.write_text("{}", encoding="utf-8")
    executor = EcoExecutor(bridge, secret_key=KEY, workspace_root=tmp_path / "workspaces")
    result = executor.execute_patch(
        baseline, patch, token, project_path=source, live_eda=True, cold_reopen_runs=2,
    )

    assert result.success
    assert [name for name, _, _ in calls] == [
        "replace", "replace", "add", "waitForPersistReady", "sch_Drc.check",
        "pcb_Document.importChanges", "pcb_Drc.check", "cold_reopen_verify",
    ]
    assert calls[0][1][0] == "R1"
    assert calls[0][1][1]["mpn"] == "NEW-RESISTOR"
    assert calls[1][1][0] == "R3"
    assert calls[1][1][1]["value"] == "2.2k"
    assert calls[2][1][0]["refdes"] == "C10"
    assert calls[5][1] == (None, True)
    assert calls[7][2]["runs"] == 2
    assert Path(calls[7][2]["project_path"]).exists()
    assert Path(calls[7][2]["project_path"]) != source
    assert result.staged_path == calls[7][2]["project_path"]
    assert result.reopen_report == {"passed": True, "reopen_count": 2}
    assert result.snapshot.reopen_count == 2
    assert source.read_text(encoding="utf-8") == "{}"


@pytest.mark.skipif(not DEFAULT_LCEDA_EXE.is_file(), reason="LCEDA Pro 4.1+ not installed")
def test_live_lceda_pro_doctor_mode_and_cold_reopen():
    bridge = LCEDAProBridge()
    doc = bridge.doctor()
    assert "endpoint" in doc
    assert doc.get("versionMatch") in (True, None)
    assert bridge.mode_query() in ("HALF_OFFLINE", "OFFLINE")

    report = bridge.cold_reopen_verify(PROJECT_FILE, runs=2)
    assert report["deterministic"] is True
    assert len(report["unique_net_hashes"]) == 1
    assert len(report["unique_bom_hashes"]) == 1
    assert report["snapshot"].reopen_count == 2
