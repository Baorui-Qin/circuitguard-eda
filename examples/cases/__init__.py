"""Runnable CircuitGuard end-to-end examples."""

from pathlib import Path

CASE_NAMES = (
    "case1_safe_ldo_eco",
    "case2_hazardous_datasheet_veto",
    "case3_mcu_sensor_interface_eco",
    "case4_mcu_sensor_board_forward_design",
    "case5_dfm_and_basic_parts_autofix",
)


def case_dir(name: str) -> Path:
    if name not in CASE_NAMES:
        raise ValueError(f"unknown case {name!r}; choose one of {CASE_NAMES}")
    return Path(__file__).resolve().parent / name


__all__ = ["CASE_NAMES", "case_dir"]
