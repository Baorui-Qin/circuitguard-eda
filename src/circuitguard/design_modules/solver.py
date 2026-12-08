"""Electrical safety checks and deterministic JLCPCB Basic-parts selection."""

from __future__ import annotations

from dataclasses import dataclass, field

from .catalog import Category, PartSpec, PARTS_CATALOG


class DesignWhitelistError(ValueError):
    """The request asks for an unapproved topology, MCU or interface."""


class SafetyConstraintError(ValueError):
    """No catalog part satisfies every requested electrical constraint."""

APPROVED_MCUS = {"CH32V203C8T6", "STM32F103C8T6", "STM32G030C8T6", "ESP32-C3FN4"}
MCU_ALIASES = {"ESP32-C3": "ESP32-C3FN4", "STM32": "STM32F103C8T6"}
APPROVED_INTERFACES = {"i2c", "uart", "rs485"}
MAX_LOW_SPEED_INTERFACES = 2
POWER_CATEGORIES = {"ldo", "sync_buck"}


@dataclass
class BoardDesignRequest:
    project_name: str = "mcu_sensor_board"
    mcu: str = "CH32V203C8T6"
    power_topology: str = "ldo"
    interfaces: list[str] = field(default_factory=lambda: ["i2c"])
    vin_v: float = 5.0
    vout_v: float = 3.3
    ambient_temp_c: float = 25.0
    max_load_a: float = 0.25
    prefer_basic_parts: bool = True
    require_guaranteed_evidence: bool = True
    board_width_mm: float = 50.0
    board_height_mm: float = 40.0


@dataclass(frozen=True)
class SolverChoice:
    part: PartSpec
    reason: str
    electrical_checks: dict[str, float]
    basic_part_savings_usd: float


class BasicPartsSolver:
    """Select only parts which pass the explicit, reproducible safety rules."""

    def validate_request(self, req: BoardDesignRequest) -> None:
        mcu = MCU_ALIASES.get(req.mcu, req.mcu)
        if mcu not in APPROVED_MCUS:
            raise DesignWhitelistError(
                f"MCU {req.mcu!r} is not approved; choose one of {sorted(APPROVED_MCUS)}"
            )
        if req.power_topology not in {"ldo", "sync_buck"}:
            raise DesignWhitelistError("power_topology must be 'ldo' or 'sync_buck'")
        if len(req.interfaces) > MAX_LOW_SPEED_INTERFACES:
            raise DesignWhitelistError("at most two low-speed interfaces are supported")
        if len(set(req.interfaces)) != len(req.interfaces):
            raise DesignWhitelistError("interfaces must not contain duplicates")
        for interface in req.interfaces:
            if interface not in APPROVED_INTERFACES:
                raise DesignWhitelistError(
                    f"interface {interface!r} is not approved; use {sorted(APPROVED_INTERFACES)}"
                )
        if abs(req.vout_v - 3.3) > 1e-6:
            raise DesignWhitelistError("only a 3.3 V output rail is supported")
        if req.vin_v <= req.vout_v:
            raise SafetyConstraintError("Vin must exceed Vout")
        if req.max_load_a <= 0:
            raise SafetyConstraintError("max_load_a must be positive")
        if req.board_width_mm <= 0 or req.board_height_mm <= 0:
            raise SafetyConstraintError("board dimensions must be positive")

    @staticmethod
    def normalize_mcu(name: str) -> str:
        return MCU_ALIASES.get(name, name)

    def select_part(
        self, category: Category, *, vin_v: float, vout_v: float,
        required_current_a: float, ambient_temp_c: float, prefer_basic: bool = True,
        require_guaranteed: bool = True, voltage_margin_ratio: float = 1.15,
        current_derating_ratio: float = 1.25,
    ) -> SolverChoice:
        if voltage_margin_ratio < 1.0 or current_derating_ratio < 1.0:
            raise SafetyConstraintError("safety margin ratios must be at least 1.0")
        if required_current_a < 0:
            raise SafetyConstraintError("required current cannot be negative")
        passing: list[tuple[PartSpec, dict[str, float]]] = []
        for part in PARTS_CATALOG:
            if part.category != category:
                continue
            checks: dict[str, float] = {}
            if require_guaranteed and part.guarantee_class != "GUARANTEED":
                continue
            if not (part.temp_min_c <= ambient_temp_c <= part.temp_max_c):
                continue
            if category in POWER_CATEGORIES:
                if part.vin_min_v <= 0 or part.vin_max_v < part.vin_min_v:
                    continue
                # Reserve 15% of the specified input range at both ends.
                effective_vin = vin_v / voltage_margin_ratio
                if not (part.vin_min_v <= effective_vin <= part.vin_max_v / voltage_margin_ratio):
                    continue
                dropout_margin = vin_v - part.dropout_v - vout_v
                if dropout_margin < 0:
                    continue
                if part.iout_max_a < required_current_a * current_derating_ratio:
                    continue
                checks = {
                    "input_operating_margin_v": min(
                        vin_v - part.vin_min_v, part.vin_max_v - vin_v,
                    ),
                    "dropout_margin_v": dropout_margin,
                    "current_headroom_a": part.iout_max_a - required_current_a * current_derating_ratio,
                }
            else:
                # Passive/connector current ratings are not regulator ratings.
                # Capacitor voltage rating still must cover the connected rail.
                if part.category == "capacitor" and vin_v > part.voltage_rating_v:
                    continue
            passing.append((part, checks))
        if not passing:
            raise SafetyConstraintError(
                f"no {category} part satisfies Vin={vin_v:g}V, Vout={vout_v:g}V, "
                f"I={required_current_a:g}A, T={ambient_temp_c:g}C"
            )

        def basic_key(item: tuple[PartSpec, dict[str, float]]) -> tuple[float, float, float, str]:
            part = item[0]
            tier = 0 if part.part_tier == "BASIC" else 1
            return (tier, part.feeder_fee_usd, part.unit_price_usd, part.lcsc_part)

        def cost_key(item: tuple[PartSpec, dict[str, float]]) -> tuple[float, str]:
            return (item[0].unit_price_usd + item[0].feeder_fee_usd, item[0].lcsc_part)

        best = min(passing, key=basic_key) if prefer_basic else min(passing, key=cost_key)
        extended = [item for item in passing if item[0].part_tier == "EXTENDED"]
        best_extended = min(extended, key=cost_key) if extended else None
        savings = 0.0
        if best_extended:
            savings = max(
                0.0,
                best_extended[0].unit_price_usd + best_extended[0].feeder_fee_usd
                - best[0].unit_price_usd - best[0].feeder_fee_usd,
            )
        reason = (
            f"selected {best[0].mpn}: all requested electrical checks passed; "
            + ("Basic Parts preferred" if prefer_basic else "lowest landed cost")
        )
        return SolverChoice(best[0], reason, best[1], round(savings, 6))

    def find_basic_equivalent(
        self, lcsc_part: str, mpn: str = "", *, vin_v: float = 5.0,
        required_current_a: float = 0.1, ambient_temp_c: float = 25.0,
    ) -> PartSpec | None:
        source = next(
            (p for p in PARTS_CATALOG if p.lcsc_part == lcsc_part or (mpn and p.mpn == mpn)),
            None,
        )
        if source is None:
            return None
        if source.part_tier == "BASIC":
            return source
        target_vout = source.vout_v if source.vout_v else 3.3
        candidates: list[PartSpec] = []
        for part in PARTS_CATALOG:
            if part.part_tier != "BASIC" or part.category != source.category:
                continue
            if part.guarantee_class != "GUARANTEED":
                continue
            if not (part.temp_min_c <= ambient_temp_c <= part.temp_max_c):
                continue
            explicit = (
                bool(set(part.is_drop_in_for) & {source.lcsc_part, source.mpn})
                or bool(set(source.is_drop_in_for) & {part.lcsc_part, part.mpn})
            )
            same_passive = (
                source.category in {"resistor", "capacitor"}
                and part.value == source.value
                and part.package == source.package
                and part.voltage_rating_v >= source.voltage_rating_v
            )
            if not (explicit or same_passive):
                continue
            if source.category in POWER_CATEGORIES:
                if not (part.vin_min_v <= vin_v / 1.15 <= part.vin_max_v / 1.15):
                    continue
                if vin_v - part.dropout_v < target_vout:
                    continue
                if part.iout_max_a < required_current_a * 1.25:
                    continue
            if source.category == "capacitor" and vin_v > part.voltage_rating_v:
                continue
            candidates.append(part)
        if not candidates:
            return None
        return min(candidates, key=lambda p: (p.unit_price_usd + p.feeder_fee_usd, p.lcsc_part))
