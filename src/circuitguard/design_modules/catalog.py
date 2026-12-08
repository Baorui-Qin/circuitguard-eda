"""Curated, dependency-free JLCPCB parts used by the design synthesizer.

Ratings are design inputs, not a substitute for checking the current
manufacturer datasheet before fabrication.  Basic/Extended tiers and prices
are snapshots and should be refreshed from JLCPCB's current assembly data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Category = Literal[
    "usb_c", "esd", "ldo", "sync_buck", "mcu", "sensor_i2c", "uart_iface",
    "rs485_trx", "resistor", "capacitor", "inductor", "diode", "crystal", "header",
]
GuaranteeClass = Literal["GUARANTEED", "TYPICAL_ONLY", "UNKNOWN"]


@dataclass(frozen=True)
class PinDef:
    """One package pad and its electrical function."""

    pad_number: str
    role: str


@dataclass(frozen=True)
class EvidenceMeta:
    """Normalized provenance for a manufacturer rating."""

    qualifier: str
    guarantee_class: GuaranteeClass
    conditions: str
    provenance: str


@dataclass(frozen=True)
class PartSpec:
    lcsc_part: str
    mpn: str
    category: Category
    package: str
    part_tier: Literal["BASIC", "EXTENDED"]
    feeder_fee_usd: float
    unit_price_usd: float
    vin_min_v: float = 0.0
    vin_max_v: float = 0.0
    vout_v: float = 0.0
    iout_max_a: float = 0.0
    dropout_v: float = 0.0
    esd_kv: float = 0.0
    temp_min_c: float = -40.0
    temp_max_c: float = 85.0
    pinout: dict[str, str] = field(default_factory=dict)
    guarantee_class: GuaranteeClass = "UNKNOWN"
    evidence: dict[str, object] = field(default_factory=dict)
    value: str | None = None
    is_drop_in_for: list[str] = field(default_factory=list)
    voltage_rating_v: float = 0.0


def _evidence(
    guarantee: GuaranteeClass,
    conditions: str,
    provenance: str,
    qualifier: str | None = None,
) -> dict[str, object]:
    return {
        "qualifier": qualifier or guarantee,
        "guarantee_class": guarantee,
        "conditions": conditions,
        "provenance": provenance,
    }


def _part(
    lcsc: str, mpn: str, category: Category, package: str, tier: str,
    price: float, *, temp: tuple[float, float] = (-40.0, 85.0),
    guarantee: GuaranteeClass = "GUARANTEED", pins: dict[str, str] | None = None,
    value: str | None = None, drop_in: list[str] | None = None,
    conditions: str = "Datasheet operating ratings; verify current revision before release.",
    **ratings: float,
) -> PartSpec:
    return PartSpec(
        lcsc_part=lcsc, mpn=mpn, category=category, package=package,
        part_tier="BASIC" if tier == "BASIC" else "EXTENDED",  # type: ignore[arg-type]
        feeder_fee_usd=0.0 if tier == "BASIC" else 3.0,
        unit_price_usd=price, temp_min_c=temp[0], temp_max_c=temp[1],
        pinout=pins or {}, guarantee_class=guarantee,
        evidence=_evidence(guarantee, conditions, f"Manufacturer datasheet / JLCPCB {lcsc}"),
        value=value, is_drop_in_for=drop_in or [], **ratings,
    )


def _mcu_pins(mpn: str) -> dict[str, str]:
    # Representative package pin map with power, reset, debug, crystal and
    # peripheral aliases. GPIO labels describe assigned board functions.
    common = {
        "1": "VDD_1", "8": "VDD_2", "24": "VDD_3", "36": "VDD_4", "47": "VDDA",
        "9": "VSS", "23": "VSS", "35": "VSS", "48": "VSS",
        "7": "NRST", "44": "BOOT0", "37": "SWDIO", "38": "SWCLK",
        "29": "I2C1_SCL", "30": "I2C1_SDA", "42": "UART1_TX", "43": "UART1_RX",
        "14": "USB_DP", "15": "USB_DM",
        "16": "RS485_TX", "17": "RS485_RX", "18": "RS485_DE",
        "26": "XTAL_1", "27": "XTAL_2",
    }
    if mpn == "CH32V203C8T6":
        return {
            "1": "VBAT",
            "5": "OSC_IN/PD0", "6": "OSC_OUT/PD1",
            "7": "NRST", "8": "VSSA", "9": "VDDA",
            "12": "PA2/ADC2", "13": "PA3/ADC3", "14": "PA4/ADC4/DAC0",
            "23": "VSS_1", "24": "VDD_VIO_1", "25": "PB12", "26": "PB13",
            "30": "PA9", "31": "PA10", "32": "PA11/USB1DM", "33": "PA12/USB1DP",
            "34": "PA13/SWDIO", "35": "VSS_2", "36": "VDD_2", "37": "PA14/SWCLK",
            "42": "PB6", "43": "PB7", "44": "BOOT0", "47": "VSS_3", "48": "VDD_VIO_3",
        }
    if mpn == "ESP32-C3FN4":
        return {
            "1": "GND", "2": "3V3", "3": "EN", "4": "USB_D-", "5": "USB_D+",
            "6": "IO4", "7": "IO5", "8": "IO6", "9": "IO7", "10": "IO8",
            "11": "IO9", "12": "GND", "13": "0VDD", "14": "IO1", "15": "IO2",
            "16": "IO3", "17": "GND", "18": "IO10", "19": "IO11", "20": "IO12",
            "21": "IO13", "22": "IO14", "23": "IO15", "24": "IO16", "25": "IO17",
            "26": "IO18", "27": "IO19", "28": "GND", "29": "0VDD", "30": "XTAL_1",
            "31": "XTAL_2", "32": "GND",
        }
    return common


def _typec_pins() -> dict[str, str]:
    # Mid-mount, 16-pin Type-C receptacle with paired power/ground pads.
    return {
        "A1B12": "GND", "A4B9": "VBUS", "A5": "CC1", "A6": "DP1", "A7": "DN1",
        "A8": "SBU1", "B1A12": "GND", "B4A9": "VBUS", "B5": "CC2",
        "B6": "DP2", "B7": "DN2", "B8": "SBU2",
    }


def _pins(**roles: str) -> dict[str, str]:
    return roles


def _r(lcsc: str, value: str, package: str, price: float,
       tier: str = "BASIC", drop_in: list[str] | None = None) -> PartSpec:
    return _part(lcsc, f"RC0603{value}", "resistor", package, tier, price,
                 value=value, drop_in=drop_in, vin_max_v=75.0, iout_max_a=0.1,
                 pins=_pins(**{"1": "PAD1", "2": "PAD2"}))


def _c(lcsc: str, value: str, package: str, voltage: float, dielectric: str,
       price: float, tier: str = "BASIC", drop_in: list[str] | None = None) -> PartSpec:
    return _part(lcsc, f"CL{package}{value}", "capacitor", package, tier, price,
                 value=value, drop_in=drop_in, vin_max_v=float(voltage),
                 voltage_rating_v=float(voltage),
                 pins=_pins(**{"1": "PAD1", "2": "PAD2"}),
                 conditions=f"{voltage:g} V rated {dielectric} capacitor; DC bias derating must be checked.")


PARTS_CATALOG: list[PartSpec] = [
    _part("C165948", "TYPE-C-31-M-12", "usb_c", "USB_Type-C_16P", "EXTENDED", 0.42,
          pins=_typec_pins(), temp=(-25.0, 85.0)),
    _part("C7519", "USBLC6-2SC6", "esd", "SOT-23-6", "EXTENDED", 0.16,
          esd_kv=30.0, vin_max_v=5.5,
          pins=_pins(**{"1": "USB_D-", "2": "GND", "3": "USB_D+",
                        "4": "USB_D+", "5": "GND", "6": "USB_D-"})),
    _part("C2943878", "B5819W", "diode", "SOD-123", "EXTENDED", 0.035,
          vin_max_v=40.0, iout_max_a=1.0,
          pins=_pins(**{"1": "K", "2": "A"})),

    _part("C6186", "AMS1117-3.3", "ldo", "SOT-223", "BASIC", 0.09,
          vin_min_v=4.75, vin_max_v=15.0, vout_v=3.3, iout_max_a=1.0,
          dropout_v=1.3, temp=(-40.0, 125.0),
          pins=_pins(**{"1": "GND", "2": "VOUT", "3": "VIN", "4": "VOUT_TAB"})),
    _part("C82942", "ME6211C33M5G-N", "ldo", "SOT-23-5", "BASIC", 0.055,
          vin_min_v=2.0, vin_max_v=6.0, vout_v=3.3, iout_max_a=0.5,
          dropout_v=0.25,
          pins=_pins(**{"1": "VIN", "2": "VSS", "3": "CE", "4": "NC", "5": "VOUT"})),
    _part("C5446", "XC6206P332MR", "ldo", "SOT-23-3", "BASIC", 0.045,
          vin_min_v=1.8, vin_max_v=6.0, vout_v=3.3, iout_max_a=0.2,
          dropout_v=0.25,
          pins=_pins(**{"1": "VOUT", "2": "GND", "3": "VIN"})),
    _part("C460283", "TLV1117LV33DCYR", "ldo", "SOT-223", "EXTENDED", 0.42,
          vin_min_v=3.6, vin_max_v=5.5, vout_v=3.3, iout_max_a=1.0,
          dropout_v=0.45,
          pins=_pins(**{"1": "NC", "2": "VOUT", "3": "VIN", "4": "GND_TAB"})),
    _part("C78989", "SY8089AAAC", "sync_buck", "SOT-23-5", "EXTENDED", 0.32,
          vin_min_v=2.7, vin_max_v=5.5, vout_v=3.3, iout_max_a=2.0,
          dropout_v=0.1,
          pins=_pins(**{"1": "BST", "2": "GND", "3": "FB", "4": "EN", "5": "VIN"}),
          conditions="2 A requires good thermal layout; switching node is not a DC output."),
    _part("C9864", "TPS54331DR", "sync_buck", "SOIC-8", "EXTENDED", 0.65,
          vin_min_v=3.5, vin_max_v=28.0, vout_v=3.3, iout_max_a=3.0,
          dropout_v=0.1,
          pins=_pins(**{"1": "BST", "2": "GND", "3": "FB", "4": "PH",
                        "5": "VIN", "6": "EN", "7": "SS", "8": "PG"})),
    _part("SWPA4018S4R7NT", "SWPA4018S4R7NT", "inductor", "4.0x4.0mm", "EXTENDED", 0.12,
          iout_max_a=1.6, value="4.7uH", temp=(-40.0, 125.0),
          pins=_pins(**{"1": "L1", "2": "L2"})),

    _part("C3001172", "CH32V203C8T6", "mcu", "LQFP-48", "BASIC", 0.72,
          vin_min_v=2.7, vin_max_v=3.6, iout_max_a=0.05,
          pins=_mcu_pins("CH32V203C8T6")),
    _part("C51880", "STM32F103C8T6", "mcu", "LQFP-48", "BASIC", 0.88,
          vin_min_v=2.7, vin_max_v=3.6, iout_max_a=0.05,
          pins=_mcu_pins("STM32F103C8T6")),
    _part("C77794", "STM32G030C8T6", "mcu", "LQFP-48", "BASIC", 0.68,
          vin_min_v=2.7, vin_max_v=3.6, iout_max_a=0.05,
          pins=_mcu_pins("STM32G030C8T6")),
    _part("C328129", "ESP32-C3FN4", "mcu", "QFN-32", "EXTENDED", 1.15,
          vin_min_v=2.7, vin_max_v=3.6, iout_max_a=0.05,
          pins=_mcu_pins("ESP32-C3FN4")),

    _part("C77361", "SHT30-DIS-B", "sensor_i2c", "DFN-8", "EXTENDED", 0.95,
          vin_min_v=2.15, vin_max_v=5.5, iout_max_a=0.01,
          pins=_pins(**{"1": "SDA", "2": "ADDR", "3": "ALERT", "4": "SCL",
                        "5": "VDD", "6": "nRESET", "7": "R", "8": "VSS", "9": "EPAD"})),
    _part("C504493", "AHT20", "sensor_i2c", "DFN-8", "EXTENDED", 0.82,
          vin_min_v=2.2, vin_max_v=5.5, iout_max_a=0.01,
          pins=_pins(**{"1": "VDD", "2": "SDA", "3": "SCL", "4": "GND",
                        "5": "NC", "6": "NC", "7": "NC", "8": "NC"})),
    _part("C2718488", "2.54-1*4P", "uart_iface", "HDR-1x4-2.54mm", "BASIC", 0.06,
          pins=_pins(**{"1": "UART_TX", "2": "UART_RX", "3": "GND", "4": "VCC"})),
    _part("C8963", "SP3485EN-L/TR", "rs485_trx", "SOIC-8", "EXTENDED", 0.45,
          vin_min_v=3.0, vin_max_v=5.5, iout_max_a=0.03,
          pins=_pins(**{"1": "RO", "2": "RE", "3": "DE", "4": "DI", "5": "GND",
                        "6": "A", "7": "B", "8": "VCC"})),
    _part("C83420", "SM712", "rs485_trx", "SOT-23-8", "EXTENDED", 0.12,
          pins=_pins(**{"1": "A", "2": "GND", "3": "B", "4": "NC",
                        "5": "NC", "6": "NC", "7": "NC", "8": "NC"})),
    _part("C54620387", "HMT-2.54-1*4PM", "header", "HDR-1x4-2.54mm", "BASIC", 0.06,
          pins=_pins(**{"1": "SWDIO", "2": "GND", "3": "SWCLK", "4": "NRST"})),

    _r("C23186", "5.1k", "0603", 0.003),
    _r("C999001", "5.1k", "0603", 0.012, "EXTENDED", ["C23186"]),
    _r("C23162", "4.7k", "0603", 0.003),
    _r("C25804", "10k", "0603", 0.003),
    _r("C17402", "1k", "0603", 0.003),
    _r("C22787", "120", "0603", 0.003),
    _r("C23140", "33", "0603", 0.003),
    _c("C14663", "100nF", "0603", 50.0, "X7R", 0.004),
    _c("C999002", "100nF", "0603", 50.0, "X7R", 0.015, "EXTENDED", ["C14663"]),
    _c("C15850", "10uF", "0805", 25.0, "X5R", 0.025),
    _c("C999003", "10uF", "0805", 25.0, "X5R", 0.04, "EXTENDED", ["C15850"]),
    _c("C15849", "1uF", "0603", 25.0, "X5R", 0.01),
    _c("C1653", "22pF", "0603", 50.0, "C0G", 0.004),
    _part("C115962", "8MHz", "crystal", "HC-49S-SMD", "BASIC", 0.09,
          value="8MHz", pins=_pins(**{"1": "OSC1", "2": "OSC2"})),
]


PARTS_BY_LCSC = {part.lcsc_part: part for part in PARTS_CATALOG}
PARTS_BY_MPN = {part.mpn: part for part in PARTS_CATALOG}
