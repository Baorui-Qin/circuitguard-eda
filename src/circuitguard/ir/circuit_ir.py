"""Structural circuit representation, independent of any particular EDA tool."""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .canonical import _Model, _choice, _orientation, _unique, sha256_digest


class Layer(str, Enum):
    TOP = "TOP"
    BOTTOM = "BOTTOM"


class PinDirection(str, Enum):
    POWER_IN = "POWER_IN"
    POWER_OUT = "POWER_OUT"
    GROUND = "GROUND"
    INPUT = "INPUT"
    OUTPUT = "OUTPUT"
    BIDIR = "BIDIR"
    NC = "NC"
    PASSIVE = "PASSIVE"
    ANALOG = "ANALOG"


@dataclass
class PinDefinition(_Model):
    pin_number: str
    pin_name: str
    direction: PinDirection = PinDirection.BIDIR
    net: str | None = None
    voltage_max_v: float | None = None
    required: bool = True


@dataclass
class ComponentIR(_Model):
    refdes: str
    mpn: str
    lcsc_part: str | None = None
    lcsc_tier: str = "UNKNOWN"
    footprint: str = ""
    package: str = ""
    layer: Layer = Layer.TOP
    rotation_deg: float = 0.0
    pin_1_quadrant: str = "Q2"
    chirality: str = "CCW"
    pins: dict[str, PinDefinition] = field(default_factory=dict)
    pin_map: dict[str, str] = field(default_factory=dict)
    value: str | None = None
    ratings: dict[str, Any] = field(default_factory=dict)
    attributes: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        super().__post_init__()
        _choice("lcsc_tier", self.lcsc_tier, ("BASIC", "EXTENDED", "UNKNOWN"))
        _orientation(self.pin_1_quadrant, self.chirality)
        if any(k != pin.pin_number for k, pin in self.pins.items()):
            raise ValueError("pins: key must match pin_number")
        if self.pins and set(self.pin_map.values()) - self.pins.keys():
            raise ValueError("pin_map: unknown physical pad")


@dataclass
class NetNode(_Model):
    refdes: str
    pad_number: str
    pin_name: str | None = None


@dataclass
class NetIR(_Model):
    name: str
    locked: bool = False
    net_class: str = "SIGNAL"
    nodes: list[NetNode] = field(default_factory=list)

    def __post_init__(self):
        super().__post_init__()
        _unique("nodes", ((n.refdes, n.pad_number) for n in self.nodes))


@dataclass
class PowerRailSpec(_Model):
    rail_name: str
    vin_min_v: float
    vin_nom_v: float
    vin_max_v: float
    vout_nom_v: float
    vout_tol_pct: float = 5.0
    iout_max_a: float = 0.5
    temp_min_c: float = -40.0
    temp_max_c: float = 85.0
    freq_hz: float | None = None
    ripple_max_mv: float = 50.0
    transient_overshoot_max_mv: float = 150.0
    require_thermal_budget: bool = field(default=False, metadata={"omit_default": True})

    def __post_init__(self):
        super().__post_init__()
        if not self.vin_min_v <= self.vin_nom_v <= self.vin_max_v:
            raise ValueError("expected vin_min_v <= vin_nom_v <= vin_max_v")
        if self.temp_min_c > self.temp_max_c:
            raise ValueError("temp_min_c exceeds temp_max_c")
        if min(self.vout_tol_pct, self.iout_max_a, self.ripple_max_mv,
               self.transient_overshoot_max_mv) < 0:
            raise ValueError("rail tolerances and maximum current must be non-negative")
        if self.freq_hz is not None and self.freq_hz <= 0:
            raise ValueError("freq_hz must be positive")


@dataclass
class ModuleInterfaceContract(_Model):
    module_id: str
    module_role: str
    components: list[str] = field(default_factory=list)
    ports: dict[str, str] = field(default_factory=dict)
    constraints: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        super().__post_init__()
        _unique("components", self.components)


@dataclass
class CircuitIR(_Model):
    project_id: str
    board_name: str
    revision: str = "1.0"
    source_path: str | None = None
    components: dict[str, ComponentIR] = field(default_factory=dict)
    nets: dict[str, NetIR] = field(default_factory=dict)
    locked_nets: list[str] = field(default_factory=list)
    power_rails: list[PowerRailSpec] = field(default_factory=list)
    modules: list[ModuleInterfaceContract] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        super().__post_init__()
        if any(k != c.refdes for k, c in self.components.items()):
            raise ValueError("components: key must match refdes")
        if any(k != n.name for k, n in self.nets.items()):
            raise ValueError("nets: key must match net name")
        _unique("locked_nets", self.locked_nets)
        _unique("power_rails", (r.rail_name for r in self.power_rails))
        _unique("modules", (m.module_id for m in self.modules))

    def compute_digest(self) -> str:
        return sha256_digest({k: getattr(self, k) for k in (
            "components", "nets", "locked_nets", "power_rails", "modules"
        )})
