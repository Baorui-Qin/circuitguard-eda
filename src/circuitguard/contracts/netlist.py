"""Physical board records captured by an exporter."""

from dataclasses import dataclass, field

from ..ir.canonical import _Model, _choice, _digest, _orientation, _unique


@dataclass
class PhysicalNetlistRow(_Model):
    refdes: str
    pad_number: str
    net: str


@dataclass
class PhysicalBomRow(_Model):
    refdes: str
    mpn: str
    lcsc_part: str | None = None
    package: str = ""
    footprint: str = ""
    value: str | None = None
    layer: str = "TOP"
    rotation_deg: float = 0.0
    pin_1_quadrant: str = "Q2"
    chirality: str = "CCW"

    def __post_init__(self):
        super().__post_init__()
        _choice("layer", self.layer, ("TOP", "BOTTOM"))
        _orientation(self.pin_1_quadrant, self.chirality)


@dataclass
class ExportedBoardSnapshot(_Model):
    project_id: str
    board_digest: str
    netlist: list[PhysicalNetlistRow] = field(default_factory=list)
    bom: list[PhysicalBomRow] = field(default_factory=list)
    locked_nets: list[str] = field(default_factory=list)
    copper_locked_nets_hash: str | None = None
    reopen_count: int = 1
    exporter: str = "lceda-pro"

    def __post_init__(self):
        super().__post_init__()
        _digest("board_digest", self.board_digest)
        if self.copper_locked_nets_hash is not None:
            _digest("copper_locked_nets_hash", self.copper_locked_nets_hash)
        if self.reopen_count < 0:
            raise ValueError("reopen_count must be non-negative")
        _unique("bom", (row.refdes for row in self.bom))
        _unique("netlist", ((row.refdes, row.pad_number) for row in self.netlist))
        _unique("locked_nets", self.locked_nets)
