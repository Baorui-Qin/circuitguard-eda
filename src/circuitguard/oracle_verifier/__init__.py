"""Public entry points for independent ECO verification."""

from .evidence_gate import ClaimSpec, evaluate_claim
from .geometry import check_pin1_and_chirality, expected_board_chirality, expected_pin1_quadrant
from .oracle import IndependentOracle
from .power_oracle import PowerOracleResult, verify_power_rails
from .topology import (
    check_cold_reopen_netlist_consistency, check_interface_direction_invariants,
    check_io_voltage_compatibility, check_locked_nets_invariance,
    check_regulator_port_invariants, check_typec_cc_invariants,
)

__all__ = [
    "ClaimSpec", "IndependentOracle", "PowerOracleResult", "evaluate_claim",
    "check_pin1_and_chirality", "expected_board_chirality", "expected_pin1_quadrant",
    "check_cold_reopen_netlist_consistency", "check_locked_nets_invariance",
    "check_interface_direction_invariants", "check_io_voltage_compatibility",
    "check_regulator_port_invariants", "check_typec_cc_invariants", "verify_power_rails",
]
