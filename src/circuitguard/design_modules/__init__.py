"""Public API for catalog-driven, safety-constrained circuit synthesis."""

from .catalog import Category, EvidenceMeta, PARTS_BY_LCSC, PARTS_BY_MPN, PARTS_CATALOG, PartSpec, PinDef
from .power_verify import PowerRailReport, build_power_spice_netlist, verify_power_rail
from .solver import (
    APPROVED_INTERFACES, APPROVED_MCUS, MAX_LOW_SPEED_INTERFACES,
    BasicPartsSolver, BoardDesignRequest, DesignWhitelistError,
    SafetyConstraintError, SolverChoice,
)
from .synthesizer import (
    BoardSynthesizer, ExporterCallback, LiveEdaVerificationResult, ModuleContract,
    PlacementContract, PlacementRegion, SynthesizedDesign, compute_bom_cost_metrics,
    export_bundle, verify_live_eda_delivery,
)

__all__ = [
    "Category", "EvidenceMeta", "PinDef", "PartSpec", "PARTS_CATALOG",
    "PARTS_BY_LCSC", "PARTS_BY_MPN", "DesignWhitelistError",
    "SafetyConstraintError", "APPROVED_MCUS", "APPROVED_INTERFACES",
    "MAX_LOW_SPEED_INTERFACES", "BoardDesignRequest", "SolverChoice",
    "BasicPartsSolver", "ModuleContract", "PlacementRegion", "PlacementContract",
    "SynthesizedDesign", "BoardSynthesizer", "ExporterCallback", "export_bundle",
    "LiveEdaVerificationResult", "verify_live_eda_delivery", "compute_bom_cost_metrics",
    "PowerRailReport", "build_power_spice_netlist", "verify_power_rail",
]
