"""Case 5: scan and safety-gated repair DFM and Extended-part violations."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
from typing import Callable

from circuitguard.design_modules import PARTS_BY_LCSC, PARTS_BY_MPN, BasicPartsSolver
from circuitguard.dfm import DfmRepairEngine, DfmScanner, JsonBoardMutationExecutor

CASE_DIR = Path(__file__).resolve().parent


def _safety_gate(board: dict) -> Callable:
    source_rows = {item["refdes"]: item for item in board["components"]}
    solver = BasicPartsSolver()

    def gate(actions, release_token=None):
        del release_token
        for action in actions:
            if action.action_type != "SWAP_EXTENDED_TO_BASIC":
                continue
            row = source_rows[action.entity_id]
            old_lcsc = action.payload["old_lcsc_part"]
            old_mpn = action.payload["old_mpn"]
            candidate = solver.find_basic_equivalent(
                old_lcsc, old_mpn,
                vin_v=float(row.get("vin_v", 5.0)),
                required_current_a=float(row.get("iout_a", 0.1)),
                ambient_temp_c=float(row.get("ambient_temp_c", 25.0)),
            )
            if candidate is None or candidate.part_tier != "BASIC":
                return {"approved": False, "reason": "no verified Basic equivalent"}
            if candidate.lcsc_part != action.payload["lcsc_part"]:
                return {"approved": False, "reason": "swap differs from BasicPartsSolver result"}
            source = PARTS_BY_LCSC.get(old_lcsc) or PARTS_BY_MPN.get(old_mpn)
            if source is None:
                return {"approved": False, "reason": "source part is outside the safety catalog"}
            if source.category in {"resistor", "capacitor"}:
                if candidate.value != source.value or candidate.package != source.package:
                    return {"approved": False, "reason": "passive value/package changed"}
            if source.category == "capacitor" and float(row.get("vin_v", 5.0)) > candidate.voltage_rating_v:
                return {"approved": False, "reason": "capacitor voltage margin failed"}
            if source.category in {"ldo", "sync_buck"}:
                vin = float(row.get("vin_v", 5.0))
                current = float(row.get("iout_a", 0.1))
                if not (candidate.vin_min_v <= vin / 1.15 <= candidate.vin_max_v / 1.15):
                    return {"approved": False, "reason": "input-voltage margin failed"}
                if vin - candidate.dropout_v - (source.vout_v or 3.3) < 0:
                    return {"approved": False, "reason": "dropout margin failed"}
                if candidate.iout_max_a < current * 1.25:
                    return {"approved": False, "reason": "current margin failed"}
        return {"approved": True, "reason": "all swaps passed electrical margins"}
    return gate


def _netlist_signature(board: dict) -> tuple:
    return tuple(sorted((str(edge[0]), str(edge[1]), str(edge[2]))
                        for edge in board["netlist_edges"]))


def run_case(output_dir=None) -> dict:
    board = json.loads((CASE_DIR / "board_snapshot.json").read_text(encoding="utf-8"))
    before = DfmScanner().scan(board)
    if before.metrics.error_count < 6 or before.metrics.estimated_feeder_fee_usd != 12.0:
        raise RuntimeError("case 5 fixture does not contain the expected seeded violations")
    before_netlist = _netlist_signature(board)
    report = DfmRepairEngine().run_closed_loop(
        board,
        executor=JsonBoardMutationExecutor(),
        safety_gate=_safety_gate(board),
        max_iterations=3,
    )
    if not report.drc_clean_after:
        raise RuntimeError(f"DFM repair left {report.after_metrics.error_count} errors")
    if report.after_metrics.estimated_feeder_fee_usd >= before.metrics.estimated_feeder_fee_usd:
        raise RuntimeError("feeder fees did not drop")
    if _netlist_signature(report.repaired_board) != before_netlist:
        raise RuntimeError("netlist connectivity changed during repair")
    parts = {item["refdes"]: item for item in report.repaired_board["components"]}
    expected = {"R_CC1": "C23186", "C_DEC1": "C14663", "C_BULK": "C15850"}
    for refdes, lcsc in expected.items():
        if parts[refdes]["lcsc_part"] != lcsc or parts[refdes]["part_tier"] != "BASIC":
            raise RuntimeError(f"{refdes} was not converted to expected Basic part {lcsc}")
    if parts["U_LOCK"]["lcsc_part"] != "C460283":
        raise RuntimeError("locked unsafe Extended part was swapped")
    if not any(veto.entity_id == "U_LOCK" for veto in report.skipped_or_vetoed):
        raise RuntimeError("locked Extended part was not explicitly vetoed")

    out = Path(output_dir) if output_dir else Path(tempfile.mkdtemp(prefix="cg-case5-"))
    out.mkdir(parents=True, exist_ok=True)
    payload = {
        "board_name": report.board_name,
        "before_metrics": report.before_metrics.to_dict(),
        "after_metrics": report.after_metrics.to_dict(),
        "applied_actions": [action.to_dict() for action in report.applied_actions],
        "skipped_or_vetoed": [veto.to_dict() for veto in report.skipped_or_vetoed],
        "feeder_fee_saved_usd": report.feeder_fee_saved_usd,
        "drc_clean_after": report.drc_clean_after,
        "repaired_board": report.repaired_board,
        "dfm_quality_metrics": report.dfm_quality_metrics,
    }
    (out / "repaired_board.json").write_text(
        json.dumps(report.repaired_board, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out / "dfm_report.json").write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out / "dfm_report.md").write_text(report.to_markdown() + "\n", encoding="utf-8")
    return {
        "case": "case5_dfm_and_basic_parts_autofix",
        "errors_before": report.before_metrics.error_count,
        "errors_after": report.after_metrics.error_count,
        "feeder_fee_before_usd": report.before_metrics.estimated_feeder_fee_usd,
        "feeder_fee_after_usd": report.after_metrics.estimated_feeder_fee_usd,
        "feeder_fee_saved_usd": report.feeder_fee_saved_usd,
        "applied_actions": len(report.applied_actions),
        "locked_part_vetoed": "U_LOCK",
        "netlist_preserved": True,
        "drc_clean_after": report.drc_clean_after,
        "output_dir": str(out),
        "dfm_quality_metrics": report.dfm_quality_metrics,
    }


if __name__ == "__main__":
    print(json.dumps(run_case(), indent=2, sort_keys=True))
