"""Public circuit representation and ECO patch contracts."""

from .canonical import canonical_json, sha256_digest
from .circuit_ir import (
    CircuitIR, ComponentIR, Layer, ModuleInterfaceContract, NetIR, NetNode,
    PinDefinition, PinDirection, PowerRailSpec,
)
from .eco_patch import (
    AddModuleInterface, EcoOp, EcoPatch, NeedEvidence, PinRemap, ReplacePart,
    UpdatePassive, eco_op_from_dict,
)

__all__ = [
    "canonical_json", "sha256_digest", "CircuitIR", "ComponentIR", "Layer",
    "ModuleInterfaceContract", "NetIR", "NetNode", "PinDefinition", "PinDirection",
    "PowerRailSpec", "AddModuleInterface", "EcoOp", "EcoPatch", "NeedEvidence",
    "PinRemap", "ReplacePart", "UpdatePassive", "eco_op_from_dict",
]
